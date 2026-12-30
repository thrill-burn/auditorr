import os
import re
import gc
import math
import time
import shutil
import hashlib
import logging
import posixpath
import threading
import unicodedata
from array import array
from datetime import datetime, timedelta

import sources
from sources import canonical_trackers, strip_port
from arr import VIDEO_EXTENSIONS, fetch_arr_managed_paths, media_path_key
from exclusions import is_excluded, compile_exclusions
from scripts import dedupe_group_count, dedupe_row
from media_server_exclusions import expand_exclusion_patterns

from db import (
    score_weight_points,
    db_load_config, db_load_history, db_save_history,
    db_load_results, db_save_results, db_save_audit,
    db_save_upload_snapshot, db_get_upload_snapshots, db_get_recent_runs,
    db_save_change_log_entry,
    db_save_file_results, db_prepare_file_results,
    db_save_file_signatures, db_load_file_signatures, db_prepare_file_signatures,
    db_save_library_keys, db_load_library_keys,
    db_load_upload_points, db_apply_upload_point, db_has_upload_baseline,
    db_get_meta, db_set_meta, db_update_meta, db_delete_meta,
    db_publish, EXCLUSION_PATTERN_MAX_CHARS,
)
import rounds
import prune
from state import get_state, set_state, update_progress
from debug import (process_rss_mb, container_memory, host_available_mb, malloc_trim,
                   reset_peak_rss, peak_rss_since_reset_mb, rss_and_peak_mb)

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------


def get_fast_hash(filepath, size, chunk_size=65536):
    """md5 of the first, middle and last `chunk_size` bytes; the whole file when
    it is no bigger than the three chunks.

    The middle chunk is DEDUPE F7. Two encodes sharing a container header and
    trailer collided on head + tail, so they were offered as duplicates, counted
    in the headline and `duplicate_count`, and found to differ only by the
    script's `cmp` after reading both files in full. An extra chunk can only
    split a candidate set, never join one, and the hash is never persisted, so
    nothing migrates.
    """
    try:
        hasher = hashlib.md5()
        with open(filepath, 'rb') as f:
            if size <= chunk_size * 3:
                hasher.update(f.read())
            else:
                hasher.update(f.read(chunk_size))
                f.seek(size // 2 - chunk_size // 2)
                hasher.update(f.read(chunk_size))
                f.seek(-chunk_size, 2)
                hasher.update(f.read(chunk_size))
        return hasher.hexdigest()
    except Exception as e:
        log.warning(f"Hash failed for {filepath}: {e}")
        return None


# ---------------------------------------------------------------------------
# Audit stages
# ---------------------------------------------------------------------------

def _is_excluded(rel_path, filename, patterns):
    """Backward-compatible wrapper used by older tests/imports."""
    return is_excluded(rel_path, rel_path, filename, patterns)


_ROOT_NAMES = {'Torrent': 'torrents', 'Media': 'media'}
# A directory this many segments or fewer below a root is a category or a release
# folder, and one that cannot be listed hides whole releases (S03).
_UNLISTABLE_SHALLOW_DEPTH = 2
# An empty folder changed this recently may be about to be filled — a download
# starting, a move in progress — so it isn't offered (C27). qui's default.
EMPTY_DIR_GRACE_SECS = 600


# An inode no torrent claims has no trackers: one shared empty value, not an
# empty set per inode (216 bytes each, SCAN SC9). A claim replaces it with a set
# of its own, built as `set().update` built it, so its order is the same.
_NO_TRACKERS = frozenset()


def _walk_directory(base_path, source_label, inode_map, qbit_file_map, scanned_so_far, total_files, exclusion_patterns=None, total_ref=None, compiled_exclusions=None, walk_report=None, empty_dirs=None, protected_dirs=None, claims=None):
    # Returns an ordered list of file_keys (one per filesystem entry, including
    # cross-seed duplicates) instead of full record dicts. Per-file metadata
    # (rel_path, size, excluded) is folded directly into inode_map to
    # avoid holding a second equally-large data structure in memory during the walk.
    key_order   = []
    scanned     = scanned_so_far
    stat_errors = 0
    # Oldest media file, for the Next steps "Provenance" ladder. Tracked as a
    # running minimum here rather than stored per record on purpose: mtime is
    # already in the stat struct below (free), but an extra field on every
    # inode_map entry is ~8 bytes x every file in the library, which is the
    # known RAM hotspot. A scalar costs nothing.
    oldest_mtime = None
    # S03 (the 2026-09-10 outside review) — what this walk could not see. A root
    # that did not exist returned an empty walk with zero stat errors, and
    # `os.walk` had no `onerror`, so a directory that could not be listed dropped
    # everything beneath it without a word. `walk_report`, when a dict, is filled
    # in place — an out-parameter like `fetch_file_map`'s `unresolved_roots`, so
    # the four values every caller unpacks stay as they were. Counts and
    # booleans only: the audit persists it, and it reaches /api/debug/report.
    walk = walk_report if walk_report is not None else {}
    root_name = _ROOT_NAMES.get(source_label, source_label)
    walk.update(configured=bool(base_path), exists=bool(base_path) and os.path.isdir(base_path),
                files=0, stat_errors=0, unlistable=0, unlistable_shallow=0)
    if not walk['exists']:
        if base_path:
            log.warning("The %s root is not a directory inside the container — skipping its walk",
                        root_name)
        return key_order, scanned, stat_errors, oldest_mtime

    def _dir_excluded(where, rel):
        name = os.path.basename(os.fspath(where).rstrip('/\\'))
        if compiled_exclusions is not None:
            return compiled_exclusions.match(os.fspath(where), rel, name)
        return bool(exclusion_patterns) and is_excluded(os.fspath(where), rel, name,
                                                        exclusion_patterns)

    def _unlistable(err):
        where = getattr(err, 'filename', None)
        try:
            rel = os.path.relpath(os.fspath(where), base_path) if where else '.'
            rel = rel.replace('\\', '/')
            depth = len([s for s in rel.split('/') if s not in ('', '.')])
        except (TypeError, ValueError):
            rel, depth = '.', 0
        # CR6, CLEANUP C22. A folder gone since its parent was listed — a move on
        # completion, an arr renaming a folder, a Cleanup script running — hides
        # nothing, and refusing the scan for it said "check permissions". Only
        # below the root: the root itself going away is a mount, and is counted.
        if isinstance(err, FileNotFoundError) and depth > 0:
            walk['vanished'] = walk.get('vanished', 0) + 1     # sparse: rarely there
            log.info("A directory %d level(s) below the %s root went away during the walk",
                     depth, root_name)
            return
        walk['unlistable'] += 1
        # A folder an exclusion covers is counted and never refuses the scan:
        # the way out for one that stays unreadable for good, which used to
        # block every scan with no override. The always-on clutter rules (C24)
        # already cover a NAS `#recycle` and `lost+found` on a mount point. The
        # walk still does not prune excluded folders.
        if depth <= _UNLISTABLE_SHALLOW_DEPTH and not (where and _dir_excluded(where, rel)):
            walk['unlistable_shallow'] += 1
        log.warning("Could not list a directory %d level(s) below the %s root (%s)",
                    depth, root_name, type(err).__name__)

    # CLEANUP C25: the client and the disk can spell one name in two Unicode
    # forms. Only a non-ASCII path that misses pays anything: it's looked up in
    # NFC, then through `nfc_keys`, the client keys whose NFC differs from them,
    # built on the first such miss of the scan and empty on almost every library.
    # Two byte-distinct files with the same NFC name both read as the torrent's,
    # as in qui: claiming is the fail-safe direction.
    nfc_keys = None

    def _claim_by_nfc(path):
        nonlocal nfc_keys
        if nfc_keys is None:
            nfc_keys = {}
            for k in qbit_file_map:
                if not k.isascii() and not unicodedata.is_normalized('NFC', k):
                    nfc_keys[unicodedata.normalize('NFC', k)] = k
        key = unicodedata.normalize('NFC', path)
        hit = qbit_file_map.get(key)
        if hit is None and key in nfc_keys:
            hit = qbit_file_map.get(nfc_keys[key])
        return hit

    # CLEANUP C27 — empty folders, found on the walk that's already happening.
    # `empty_dirs`, a list, receives `(path, mtime)` for each folder in the
    # torrent tree holding no file at any depth, outermost only. `os.walk` is a
    # depth-first pre-order, so a folder is settled the moment the walk moves
    # out of it: empty when it has no files and every subfolder it listed was
    # walked and settled empty. A subfolder the walk never entered — a symlink,
    # unreadable, gone — never settles, so its parent isn't empty either, which
    # is what `rmdir` would say. An empty folder that is excluded, or is or
    # holds a folder the client saves into (`protected_dirs`), counts as
    # content. Held per folder on the current path only, so memory is the
    # depth of the tree plus the empty folders, never every folder.
    track_empty = empty_dirs is not None and source_label == 'Torrent'
    protected = protected_dirs or ()
    stack = []          # [path, subfolders listed, settled empty, has files, empty kids]

    def _settle(entry):
        path, n_dirs, n_empty, has_files, kids = entry
        if (stack and not has_files and n_empty == n_dirs
                and _norm_abs(path) not in protected
                and not _dir_excluded(path, os.path.relpath(path, base_path).replace('\\', '/'))):
            stack[-1][2] += 1
            stack[-1][4].append(path)       # stands for its own empty kids
        else:
            empty_dirs.extend(kids)

    for root, dirs, files in os.walk(base_path, onerror=_unlistable):
        if track_empty:
            while stack and not root.startswith(
                    stack[-1][0] if stack[-1][0].endswith(('/', os.sep)) else stack[-1][0] + os.sep):
                _settle(stack.pop())
            stack.append([root, len(dirs), 0, bool(files), []])
        rel_root = None
        for filename in files:
            full_path = os.path.join(root, filename)
            try:
                st       = os.stat(full_path)
                file_key = (st.st_dev, st.st_ino)
                size     = st.st_size
                # `relpath` of a file is its folder's, plus its name: worked
                # out once per folder, not once per file.
                if rel_root is None:
                    rel_root = os.path.relpath(root, base_path)
                rel_path = filename if rel_root == os.curdir else os.path.join(rel_root, filename)
                excluded = (compiled_exclusions.match(full_path, rel_path, filename)
                            if compiled_exclusions is not None
                            else is_excluded(full_path, rel_path, filename, exclusion_patterns))
                if source_label == 'Torrent':
                    qbit_info = qbit_file_map.get(full_path)
                    if qbit_info is None and not full_path.isascii():
                        qbit_info = _claim_by_nfc(full_path)
                else:
                    qbit_info = None
                # A live torrent's libtorrent part file (CLEANUP C18) is the
                # client's bookkeeping, not payload: claimed so Cleanup never
                # offers it, and excluded so Triage never lists it as a file
                # the arr did not import — whose row's delete removes the
                # torrent. Shown in File Explorer like a tombstone. One whose
                # torrent is gone is not claimed, and is an ordinary orphan.
                if qbit_info is not None and not excluded and sources.is_part_file_name(filename):
                    excluded = True
                # SCAN SC9: the entry is the walk's peak, alive with every
                # record, so it carries nothing it doesn't need. `key` is the
                # inode's one key tuple, which every path of it appends to the
                # key order in place of its own fresh one; `unreg_claimants` is
                # made only for an inode that has one.
                info = inode_map.setdefault(file_key, {
                    'key': file_key,
                    'trackers': _NO_TRACKERS, 'status': 'Orphaned',
                    'torrent_paths': [], 'media_paths': [], 'hash': '',
                    'instance_id': None, 'instance_name': None,
                    'tracker_health': 'unknown', 'tracker_msg': '',
                    'size': 0,
                    'torrent_rel_path': None, 'torrent_excluded': False,
                    'media_rel_path': None, 'media_excluded': False,
                })
                if source_label == 'Torrent':
                    info = inode_map[file_key]
                    # Every claim sets a client status, so 'Orphaned' here means
                    # no path walked so far is a torrent's.
                    claimed_before = info['status'] != 'Orphaned'
                    if qbit_info is not None and not claimed_before and info['torrent_paths']:
                        # The first claim on an inode the walk reached through
                        # unclaimed paths: those are leftover links (CLEANUP
                        # C17), and this path leads. The record's path, size and
                        # `excluded` come from `torrent_paths[0]`, so a leftover
                        # walked first used to name the record and govern
                        # whether the live file was hidden — a rule written for
                        # the leftover hid the torrent's own file.
                        info['stray_paths'] = list(info['torrent_paths'])
                        info['torrent_paths'].insert(0, full_path)
                        info['torrent_rel_path'] = None
                    else:
                        info['torrent_paths'].append(full_path)
                        if qbit_info is None and claimed_before:
                            # Sparse: only inodes that have one pay for the key.
                            info.setdefault('stray_paths', []).append(full_path)
                    if info['torrent_rel_path'] is None:
                        # The first claimed path wins for cross-seeded inodes,
                        # else the first walked.
                        info['size']             = size
                        info['torrent_rel_path'] = rel_path
                        info['torrent_excluded'] = excluded
                    if qbit_info:
                        if claims is not None and claimed_before:
                            # A second claimed path to one inode: a cross-seed
                            # by a distinct hardlink. Its registration and the
                            # inode's go together (PRUNE P4). Before the merge
                            # below moves the inode's hash to the healthier one.
                            claims.union(
                                sources.registration_key(info['instance_id'], info['hash']),
                                sources.registration_key(qbit_info.get('instance_id'),
                                                         qbit_info.get('hash', '')))
                        if info['trackers'] is _NO_TRACKERS:
                            info['trackers'] = set(qbit_info['trackers'])
                        else:
                            info['trackers'].update(qbit_info['trackers'])
                        info['category'] = qbit_info.get('category', '') or info.get('category', '')
                        # Cross-seeds via distinct hardlinks share an inode but
                        # have distinct paths, so each is a separate qbit_file_map
                        # entry merged here. Keep the HEALTHIEST claimant across
                        # all of this inode's paths (a path with any live torrent
                        # must never read as dead); hash/instance follow it.
                        new_health = qbit_info.get('tracker_health', 'unknown')
                        if info['hash'] == '' or \
                                sources.HEALTH_RANK.get(new_health, 1) > \
                                sources.HEALTH_RANK.get(info['tracker_health'], 1):
                            info['hash']           = qbit_info.get('hash', '')
                            info['instance_id']    = qbit_info.get('instance_id')
                            info['instance_name']  = qbit_info.get('instance_name')
                            info['tracker_health'] = new_health
                            info['tracker_msg']    = qbit_info.get('tracker_msg', '')
                        # Union unregistered claimants across every path of this
                        # inode so a dead cross-seed sibling survives the merge.
                        unreg = qbit_info.get('unreg_claimants')
                        if unreg:
                            info.setdefault('unreg_claimants', {}).update(unreg)
                        # Completion (R2). Sparse — absent means complete, which
                        # is almost every record, and an extra key on every
                        # inode_map entry is the RAM hotspot this walk is
                        # careful about. Sticky across an inode's paths for the
                        # same reason it is sticky in the source layer: a
                        # cross-seed still writing to these bytes must not have
                        # them hardlinked out from under it.
                        if qbit_info.get('incomplete'):
                            info['incomplete'] = True
                        if qbit_info.get('completion_unknown'):
                            info['completion_unknown'] = True
                        cur = info['status']
                        if qbit_info['status'] == 'Seeding' or cur == 'Seeding':
                            info['status'] = 'Seeding'
                        elif cur == 'Orphaned':
                            info['status'] = qbit_info['status']
                else:
                    inode_map[file_key]['media_paths'].append(full_path)
                    if inode_map[file_key]['media_rel_path'] is None:
                        inode_map[file_key]['media_rel_path'] = rel_path
                        inode_map[file_key]['media_excluded'] = excluded
                        if inode_map[file_key]['size'] == 0:
                            inode_map[file_key]['size'] = size
                        if not excluded and st.st_mtime > 0 and (
                                oldest_mtime is None or st.st_mtime < oldest_mtime):
                            oldest_mtime = st.st_mtime
                key_order.append(info['key'])
            except Exception as e:
                log.warning(f"Could not stat {full_path}: {e}")
                stat_errors += 1
            scanned += 1
            walk['files'] += 1
            if total_ref is not None:
                total_ref[0] += 1
                if total_ref[0] % 500 == 0:
                    set_state(total_files=total_ref[0])
            if not scanned & 127:
                update_progress(scanned, total_ref[0] if total_ref is not None else total_files)
    update_progress(scanned, total_ref[0] if total_ref is not None else total_files)
    walk['stat_errors'] = stat_errors
    if track_empty:
        while stack:
            _settle(stack.pop())
        now, settled = time.time(), []
        for path in empty_dirs:
            try:
                mtime = os.stat(path).st_mtime
            except OSError:
                continue                    # gone since: nothing to offer
            if now - mtime >= EMPTY_DIR_GRACE_SECS:
                settled.append((path, int(mtime)))
        empty_dirs[:] = settled
    return key_order, scanned, stat_errors, oldest_mtime


# Size groups larger than this are skipped entirely. Real media duplicates come
# in groups of 2-5; groups of hundreds of identically-sized files are structural
# (BDMV .bdmv/.clpi/.bup, DVD IFO/BUP) and hashing + cross-referencing them is
# what used to blow up both scan time and memory on disc-heavy libraries.
DUP_GROUP_LIMIT = 200
# Each file stores at most this many sibling paths. Without a cap a group of k
# identical files stores k*(k-1) path strings — quadratic, and the reason
# file_results JSON used to exceed SQLite's 1 GB limit on large libraries.
DUP_PATHS_PER_FILE = 10
# And at most this many of its *own* other paths (`_dedupe_paths`, F18). A
# different bound from the one above and deliberately looser: this one is linear
# in how many times a single file is hardlinked, not quadratic in a group's
# size. Truncating it costs a reclaim and never safety — the generated script
# re-reads `stat -c %h` and leaves alone any file it cannot replace whole.
DEDUPE_PATHS_PER_FILE = 20


def _info_excluded(info):
    """Effective excluded flag for an inode (torrent role wins when present)."""
    if info['torrent_rel_path'] is not None:
        return info['torrent_excluded']
    return info['media_excluded']


def _info_incomplete(info):
    """Whether this inode might not hold a whole file yet (DEDUPE F6).

    Both spellings disqualify it, and the asymmetry is the whole argument.
    qBittorrent does not preallocate by default — it writes **sparse** files,
    which report the final `st_size` while unwritten regions read as zeros. Two
    unfinished files of equal size whose written regions do not overlap land in
    the same size group, produce the same head+tail fast hash, and **pass the
    `cmp` in the generated script**, because at that moment both really are
    zeros there. `cmp` is the last line of defence for every other failure mode
    in Dedupe and it cannot help here, so the guard has to be upstream: two
    torrents hardlinked onto one inode both write to it, both are corrupt, and
    there is no recovery.

    So a missed reclaim is the cost of being wrong one way, and two destroyed
    torrents the cost of being wrong the other. "Could not determine" excludes.
    """
    return bool(info.get('incomplete') or info.get('completion_unknown'))


def _build_duplicate_map(inode_map):
    """O(n) duplicate detection: group by size, then file identity, then hash representatives only."""
    size_groups = {}
    for file_key, info in inode_map.items():
        if info['size'] > 0 and not _info_excluded(info) and not _info_incomplete(info):
            size_groups.setdefault(info['size'], []).append(file_key)

    duplicate_map = {}
    skipped_groups = 0
    for size, file_keys in size_groups.items():
        if len(file_keys) <= 1:
            continue
        if len(file_keys) > DUP_GROUP_LIMIT:
            skipped_groups += 1
            continue
        hash_to_keys = {}
        for file_key in file_keys:
            info = inode_map[file_key]
            paths = info['torrent_paths'] or info['media_paths']
            if not paths:
                continue
            fh = get_fast_hash(paths[0], size)
            if fh:
                hash_to_keys.setdefault(fh, []).append(file_key)
        for fh, dup_keys in hash_to_keys.items():
            if len(dup_keys) <= 1:
                continue
            for file_key in dup_keys:
                others = duplicate_map.setdefault(file_key, [])
                for o in dup_keys:
                    if len(others) >= DUP_PATHS_PER_FILE:
                        break
                    if o != file_key:
                        oinfo  = inode_map[o]
                        opaths = oinfo['torrent_paths'] or oinfo['media_paths']
                        if opaths:
                            others.append(opaths[0])
    if skipped_groups:
        log.info(f"Duplicate detection: skipped {skipped_groups} size group(s) larger than "
                 f"{DUP_GROUP_LIMIT} files (structural files, e.g. disc folders).")
    return duplicate_map


_norm_abs = sources.norm_abs     # the one spelling comparisons share (CR14)


def _match_key(path):
    """A disk path and a client's, spelled to compare: `_norm_abs`, then NFC.

    A failed listing's save path comes from the client and the orphan beside it
    from the disk. If the two spell an accented folder in different Unicode
    forms, a plain comparison marks nothing `unverified`, which is the unsafe
    direction (CLEANUP C25). A key only, never a path to act on.
    """
    return sources.nfc(_norm_abs(path))


def _path_under(path, root):
    """`path` is `root` or inside it. Both already `_norm_abs`'d; a root of '' or
    '/' contains everything."""
    if root in ('', '/'):
        return True
    return path == root or path.startswith(root + '/')


def unverified_spec(report, unresolved_roots):
    """Which orphans the scan could not ask about, or None (CLEANUP §5.3).

    Since Phase 2 a failed listing claims whatever sits at its roots, so a
    per-file unknown is derived here rather than guessed, from two facts:

    * **`all`** — the scan persisted even though a client instance failed: a
      torrent on the instance that did not answer is invisible, so every orphan
      of that scan is `unverified`. **No persisted scan reaches this today.**
      Since decision 1 (a) (Phase 12) `instances_unavailable` refuses on every
      trigger, a manual scan included, so a scan carrying `instances_failed`
      never persists. Kept as defence in depth, for a guard that ever loosens
      (CODE_REVIEW_2026-09-27 CR12, CLEANUP C21).
    * **`roots`** — torrents whose listing failed *and* whose disk fallback found
      nothing (`listing_unresolved`). Their files could be anywhere under their
      save path, so every orphan under it is `unverified`. Blunt when it fires —
      it can cover a whole category dir — but near-empty on a sane install, the
      fail-safe direction, and gone on the next clean scan.

    `unresolved_roots` comes out of `sources.fetch_file_map` in memory only; the
    persisted source report carries counts and must stay free of paths.
    """
    failed = bool((report or {}).get('instances_failed'))
    roots = sorted({_match_key(r) for r in (unresolved_roots or []) if r})
    if not failed and not roots:
        return None
    return {'all': failed, 'roots': roots}


def _torrent_tree_base(info):
    """The walk's own prefix for this inode's torrent paths, or None.

    `torrent_rel_path` is `os.path.relpath(first path, LOCAL_PATH)` and the first
    entry of `torrent_paths` is that path, both from one `os.walk` — so the base
    is a string suffix-strip, and every other torrent path of the inode shares
    it. No `relpath` over mixed separators (the `_local_to_abs` trap), and no
    `LOCAL_PATH` threaded through.
    """
    paths = info.get('torrent_paths') or []
    rel = info.get('torrent_rel_path')
    if not paths or not rel or not paths[0].endswith(rel):
        return None
    return paths[0][:len(paths[0]) - len(rel)]


def _stamp_orphan(record, info, compiled_exclusions, unverified):
    """What Cleanup needs about one orphaned inode that only the walk knows.

    Sparse, and written **only on non-excluded orphans** — the `dead_siblings` /
    `incomplete` rule: a field on every torrent-file record multiplies across
    the library and grows `files_json`. Bounded by the orphan count, and run once
    per scan where the page used to stat per load.

    * `mtime`, `nlink` — one `os.stat` of the walked path (C9, C6). Not a field
      on `inode_map`, which every file would pay for (`_walk_directory`'s
      `oldest_mtime` note). A failed stat leaves both absent, and absence reads
      as the alarming state downstream (`app._cleanup_state`).
    * `other_paths` — the inode's *other* torrent-tree paths, relative and posix
      (C5). `_assemble_records` emits one record per inode, and it used to keep
      only the first path: a distinct-hardlink cross-seed whose registrations
      had both gone listed one file, and the second could never be cleaned up
      through the workflow at all. An excluded sibling path is not listed — it
      is not the user's to delete — and `nlink` then counts it as a link that
      survives.
    * `unverified` — see `unverified_spec`.
    """
    paths = info.get('torrent_paths') or []
    if paths:
        try:
            st = os.stat(paths[0])
            record["mtime"] = int(st.st_mtime)
            record["nlink"] = int(st.st_nlink)
        except (OSError, ValueError, OverflowError):
            pass
    base = _torrent_tree_base(info)
    others = []
    for p in paths[1:]:
        if base is None or not p.startswith(base):
            continue
        rel = p[len(base):].replace('\\', '/')
        if compiled_exclusions is not None and \
                compiled_exclusions.match(p, rel, os.path.basename(p)):
            continue
        others.append(rel)
    if others:
        record["other_paths"] = others
    if unverified and (unverified.get('all') or any(
            _path_under(_match_key(p), root) for p in paths for root in unverified['roots'])):
        record["unverified"] = True


def _extra_torrent_paths(inode_map):
    """Every torrent-tree path that is *not* on a record: `(rel posix | None, unclaimed)`.

    A record carries its inode's first path only, so a live distinct-hardlink
    cross-seed's second path sits under some folder while appearing on no
    record at all. Lazy on purpose — the exclusivity test consumes it path by
    path and accumulates nothing. `None` means a path could not be placed
    relative to the torrent tree (not reachable by construction); the consumer
    then refuses every folder rather than guess.

    `unclaimed` is true for every path of an orphan and for a live inode's
    leftover links (C17). A record's first path is the inode's first *claimed*
    one, so excluding a leftover's folder leaves the live file's `excluded`
    alone, and a leftover is no more a reason to refuse a folder than an orphan.
    """
    for info in inode_map.values():
        paths = info.get('torrent_paths') or []
        if len(paths) < 2 or info.get('torrent_rel_path') is None:
            continue
        base = _torrent_tree_base(info)
        orphan = info.get('status') == 'Orphaned'
        stray = set(info.get('stray_paths') or ())
        for p in paths[1:]:
            unclaimed = orphan or p in stray
            if base is None or not p.startswith(base):
                yield None, unclaimed
            else:
                yield p[len(base):].replace('\\', '/'), unclaimed


def _leftover_record(file_key, info, compiled_exclusions, unverified):
    """A Cleanup row for a live inode's leftover links, or None (CLEANUP C17).

    A **leftover link** is a torrent-tree path that no torrent claims, to bytes a
    torrent still claims at another path: typically the folder of a cross-seed
    removed with *keep files*. Orphanhood is decided per inode, so one claimed
    path made every path of the inode read as seeding, and the leftover was in
    no report anywhere. Deleting it frees nothing, which is why the byte-shaped
    report never needed it. It still matters: a tool that judges "imported" by
    counting hardlinks reads the leftover as a library copy, and keeps a torrent
    the arr never imported — a qui automation, in issue #26.

    Shaped like an orphan record so Cleanup's paths, states, re-verify and
    script take it unchanged: `path` is the first leftover, `other_paths` the
    rest, `leftover: True` is what `app._cleanup_state` reads. It rides the
    carrier's record as `leftover` (sparse) rather than the torrent list, whose
    every consumer counts one record per inode. Its `excl_folder` is its own,
    because a carrier can hold Triage's.

    Leftovers the exclusion rules cover are dropped, as `_stamp_orphan` drops an
    excluded sibling. `unverified` follows `unverified_spec`: a torrent on an
    instance that did not answer, or under an unresolved save path, may claim
    the leftover too.
    """
    strays = info.get('stray_paths')
    if not strays or info.get('status') == 'Orphaned':
        return None
    base = _torrent_tree_base(info)
    if base is None:
        return None
    rels, kept = [], []
    for p in strays:
        if not p.startswith(base):
            continue
        rel = p[len(base):].replace('\\', '/')
        if compiled_exclusions is not None and \
                compiled_exclusions.match(p, rel, os.path.basename(p)):
            continue
        rels.append(rel)
        kept.append(p)
    if not rels:
        return None
    rec = {
        "path": rels[0], "size": info['size'], "inode": file_key[1],
        "file_id": f"{file_key[0]}:{file_key[1]}",
        "leftover": True,
    }
    if len(rels) > 1:
        rec["other_paths"] = rels[1:]
    try:
        rec["mtime"] = int(os.stat(kept[0]).st_mtime)
    except (OSError, ValueError, OverflowError):
        pass
    if unverified and (unverified.get('all') or any(
            _path_under(_match_key(p), root) for p in kept for root in unverified['roots'])):
        rec["unverified"] = True
    return rec


def cleanup_working_set(torrent_files):
    """What the Cleanup page and its delete script read: orphans, then leftovers.

    The compact `cleanup` row, and `app._cleanup_records`' fallback over the
    full list, are both this, so the two cannot disagree.
    """
    return ([f for f in torrent_files if _is_cleanup_relevant(f)]
            + [f['leftover'] for f in torrent_files if f.get('leftover')])


# The most folders the `cleanup_folders` row keeps of each kind. The page lists
# them, and the count in the details is the whole number either way.
CLEANUP_FOLDERS_MAX = 500


def cleanup_unchecked_folders(fallback_roots, local_path):
    """The torrent folders a scan claimed whole because their file list didn't load (C26).

    `fetch_file_map`'s `fallback_roots`: each torrent whose files came from the
    disk fallback. Everything under its folder was claimed for it, so a stray
    file in there can't be an orphan on this scan. Relative to `LOCAL_PATH`,
    posix, sorted, without duplicates; a root outside the torrent folder isn't
    Cleanup's to mention.
    """
    base = _norm_abs(local_path)
    if not base:
        return []
    prefix = base.rstrip('/') + '/'
    out = set()
    for r in fallback_roots or ():
        n = _norm_abs(r)
        if n.startswith(prefix) and len(n) > len(prefix):
            out.add(n[len(prefix):])
    return sorted(out)


def protected_dirs(save_dirs, local_path):
    """Every folder an empty-folder offer must leave alone (C27), normalised.

    The torrent root, every folder the client saves into (`save_scope`'s
    `dirs`: live save paths, category folders, the default and incomplete
    folders) and every folder above one. A few strings per category.
    """
    out = set()
    for d in list(save_dirs or ()) + [local_path]:
        n = _norm_abs(d)
        while n and n not in out:
            out.add(n)
            parent = posixpath.dirname(n)
            if parent == n:
                break
            n = parent
    return out


def cleanup_empty_folders(empty_dirs, local_path):
    """The walk's empty folders as Cleanup rows: `{path, mtime}`, oldest first (C27).

    Relative to `LOCAL_PATH` and posix, in the disk's own spelling, since a
    script line removes them.
    """
    base = _norm_abs(local_path)
    if not base:
        return []
    prefix = base.rstrip('/') + '/'
    out = []
    for path, mtime in empty_dirs or ():
        n = _norm_abs(path)
        if n.startswith(prefix) and len(n) > len(prefix):
            out.append({'path': n[len(prefix):], 'mtime': mtime})
    out.sort(key=lambda r: (r['mtime'], r['path']))
    return out


def _dedupe_paths(tree_paths):
    """This inode's *other* paths in the record's own tree (DEDUPE F18).

    A record spells one path of its own tree — the first the walk saw — and
    `linked_paths` spells every path of the other tree, so an inode walked in
    both trees is already described in full by its pair of records. What no
    record names is a **second path in the record's own tree**: a cross-seed
    hardlinked into two tracker directories and never imported, which on a
    cross-seeding box is the ordinary case rather than the exotic one.

    Dedupe is the consumer that needs every path of a copy, because its script
    replaces all of a file's paths or none of them (§5.4). With the second path
    missing the script read `st_nlink` 2 against one listed path and left the
    file alone — safe, and nothing reclaimed. **Joloxx9 found this (PR #24)**,
    on `main`, where the same gap instead *split* the file and claimed the bytes.

    Sparse, and only on records the duplicate map named — the
    `dead_siblings`/`incomplete` rule: a key on every record multiplies across
    the library and grows `files_json`. Excluded paths are deliberately **not**
    filtered out here, unlike `_stamp_orphan`'s `other_paths`: `_build_dup_groups`
    drops them against the rules as they are *now*, which is how it already
    treats `linked_paths`, so a pattern removed in Config takes effect on the
    next page load rather than on the next scan.
    """
    return tree_paths[1:1 + DEDUPE_PATHS_PER_FILE]


def _assemble_records(torrent_key_order, media_key_order, inode_map, duplicate_map,
                      compiled_exclusions=None, unverified=None, unmanaged=None, counts=None,
                      torrent_folders=None, unlinked_keys=None):
    """`unmanaged`: `unmanaged_test`'s answer for one library path, when the arrs
    gave a whole one. Each unseeded library record it says no arr holds is
    stamped `unmanaged`, here, in the loop that builds the records, so the
    stamp costs no pass of its own; `counts['unmanaged']` says how many. It
    also names `extra_links` (`_mark_extra_links`), and `counts['extra_links']`
    says how many files have them.

    `torrent_folders`, when a dict, is filled by `_mark_whole_torrents` with
    each top-level torrent folder's registrations, for `exclusion_suggestions`.

    `unlinked_keys`, when an `array('q')`, gets `library_keys`' key for each
    library record no torrent file is linked to, in record order, here in the
    branches that already run only for those, so it costs no pass of its own."""
    if unverified:
        # Normalised once here as well as in `unverified_spec`: every comparison
        # below is against `_match_key` paths, and a root spelled any other way
        # would silently mark nothing — the unsafe direction.
        unverified = {'all': bool(unverified.get('all')),
                      'roots': [_match_key(r) for r in (unverified.get('roots') or []) if r]}
    torrent_files_data, sidecar_candidates = [], []
    # An inode emitted is marked on its own entry, which has room for the key
    # (SCAN SC9), not in a set of every key: `torrent_record` (the record, read
    # by the library loop below) and `media_done`. So this marks the inode map
    # it's given, and is called once per map, as the scan does.
    for file_key in torrent_key_order:
        # Cross-seeded files share an inode across multiple torrent directories.
        # Only emit one entry per unique inode so the file browser and health
        # metrics don't count the same physical file N times (once per cross-seed).
        info    = inode_map[file_key]
        if 'torrent_record' in info:
            continue
        file_id = f"{file_key[0]}:{file_key[1]}"
        # Unregistered cross-seed claimants other than the kept (healthiest) one:
        # dead torrent registrations whose payload is still alive on this inode.
        # Only meaningful (and only emitted) when the kept claimant is itself
        # alive — a fully-dead path is a dead_seed, handled separately.
        kept_hash     = info.get('hash', '')
        dead_siblings = [c for h, c in info.get('unreg_claimants', {}).items()
                         if h != kept_hash] if info.get('tracker_health') != 'unregistered' else []
        # A torrent is imported iff a hardlink to its inode exists inside the
        # media library (the media walk populates media_paths). nlink > 1 is
        # NOT a valid proxy: cross-seeding hardlinks the same release across
        # several tracker dirs, so nlink > 1 is true for never-imported files
        # too (issue #15).
        imported = len(info['media_paths']) > 0
        record = {
            "path": info['torrent_rel_path'], "size": info['size'], "inode": file_key[1],
            "file_id": file_id,
            "status": info['status'],
            "imported": imported,
            "trackers": list(info['trackers']) or ["None"],
            "linked_paths": info['media_paths'],
            "duplicate_paths": duplicate_map.get(file_key, []),
            "excluded": info['torrent_excluded'],
            "hash": info.get('hash', ''),
            "category": info.get('category', ''),
            "instance_id":   info.get('instance_id'),
            "instance_name": info.get('instance_name'),
            "tracker_health": info.get('tracker_health', 'unknown'),
            "tracker_msg":    info.get('tracker_msg', ''),
        }
        if dead_siblings:
            record["dead_siblings"] = dead_siblings
        if file_key in duplicate_map:
            extra = _dedupe_paths(info['torrent_paths'])
            if extra:
                record["dedupe_paths"] = extra
        # Completion, written only when it is not "complete" — the same sparse
        # shape as dead_siblings above, and for the reason `seeding_time`
        # established: a field on every file record multiplies across every file
        # of every torrent and grows files_json, the known RAM hotspot. This is
        # deliberately NOT a fourth value of `status`, which is read by
        # _is_not_imported_torrent, _is_triage_relevant, count_triage_items, the
        # File Explorer filters and Cleanup — widening that vocabulary would
        # touch all of them.
        if info.get('incomplete'):
            record["incomplete"] = True
        elif info.get('completion_unknown'):
            record["completion_unknown"] = True
        if info['status'] == 'Orphaned' and not info['torrent_excluded']:
            _stamp_orphan(record, info, compiled_exclusions, unverified)
        elif info.get('stray_paths'):
            leftover = _leftover_record(file_key, info, compiled_exclusions, unverified)
            if leftover:
                record["leftover"] = leftover
        # `_mark_sidecars`' first pass, here so that an imported file costs it
        # nothing: a library with nothing to stamp never pays for a second walk.
        if not imported and _is_sidecar_candidate(record):
            sidecar_candidates.append(record)
        info['torrent_record'] = record
        torrent_files_data.append(record)
    media_files_data = []
    # The keys cost a hash per unlinked record. What pays for them, in this
    # loop: `duplicate_map` is looked up once a record, not twice (a tuple key
    # hashes again on every lookup), and `torrent_paths` once, not twice.
    add_key = (unlinked_keys if unlinked_keys is not None else array('q')).append
    # A library file at more than one library path (`_mark_extra_links`). Only
    # a file's second path reaches the `media_done` branch, so they're
    # collected there and a file at one path pays nothing for it. Only with a
    # whole answer from every arr, which is what tells the paths apart (R1).
    more = [] if unmanaged is not None else None
    for file_key in media_key_order:
        info    = inode_map[file_key]
        if 'media_done' in info:
            if more is not None:
                more.append(info)
            continue
        # A linked inode's torrent record holds an equal `file_id` and
        # `trackers`: the library record takes the same objects (SCAN SC9).
        twin = info.get('torrent_record')
        linked = info['torrent_paths']
        size = info['size']
        dups = duplicate_map.get(file_key)
        record = {
            "path": info['media_rel_path'], "size": size, "inode": file_key[1],
            "file_id": twin['file_id'] if twin else f"{file_key[0]}:{file_key[1]}",
            "status": info['status'], "imported": True,
            "trackers": twin['trackers'] if twin else (list(info['trackers']) or ["None"]),
            "linked_paths": linked,
            "duplicate_paths": dups if dups is not None else [],
            "excluded": info['media_excluded'],
        }
        # The inode is marked emitted with its record, which a later path of it
        # reads in `_mark_extra_links`.
        info['media_done'] = record
        if dups is not None:
            extra = _dedupe_paths(info['media_paths'])
            if extra:
                record["dedupe_paths"] = extra
            if not linked:
                add_key(hash((file_key[1], size)))
        # Unseeded as the map reads it (`_map_state_media`); a linked file,
        # most of a library, leaves at the first test.
        elif not linked:
            add_key(hash((file_key[1], size)))
            if unmanaged is not None and not record['excluded'] and unmanaged(record['path']):
                record['unmanaged'] = True
                counts['unmanaged'] += 1
        media_files_data.append(record)
    if more:
        _mark_extra_links(more, unmanaged, compiled_exclusions, counts)
    # Before the whole-torrent stamps, which read it.
    _mark_sidecars(torrent_files_data, sidecar_candidates)
    _mark_whole_torrents(torrent_files_data, media_files_data, folders=torrent_folders)
    _mark_cleanup_folders(torrent_files_data, media_files_data,
                          extra_paths=_extra_torrent_paths(inode_map),
                          leftovers=[r['leftover'] for r in torrent_files_data if r.get('leftover')])
    return torrent_files_data, media_files_data


def _mark_extra_links(infos, unmanaged, compiled_exclusions, counts):
    """Extra links (2026-12-14): a library file an arr holds, at a second
    library path no arr holds.

    One record stands for an inode, named after the first library path the walk
    reached, so a second path went nowhere: a movie hardlinked into a folder no
    arr holds, which a media server can list as a film of its own, and Prune
    then reads the arr's movie as one the server can't place. For each library
    file at more than one
    library path, given as its inode entries (once per extra path; repeats are
    skipped), this:

    1. **Names the record after a path an arr holds**, when the walk reached one
       it doesn't first: the torrent tree's rule (C17, a record is named after
       its first *claimed* path) in the library. Its `excluded` is that path's,
       so whether an exclusion hides the arr's file no longer depends on walk
       order, and an `unmanaged` stamp the stray path earned goes. Its
       `dedupe_paths` are worked out again from its new first path.
    2. **Lists the paths no arr holds and no rule excludes** as `extra_links`,
       full paths like `linked_paths` and `dedupe_paths`, sparse. A path a rule
       covers is the way to keep a deliberate second folder (a curated library
       of hardlinks) off the list. An excluded record lists none.

    Nothing where no path, or every path, is an arr's: a stray file at two
    paths is Unmanaged already, and two arrs (a 4K and a 1080p Radarr) may
    share a file. `counts['extra_links']` counts the files listed. `unmanaged`
    is `unmanaged_test`'s, whose `root` turns a path into the walk's relative
    one; these files are few, so the long ways are fine here.
    """
    root = getattr(unmanaged, 'root', None)
    if not root:
        return
    seen = set()
    for info in infos:
        if id(info) in seen:
            continue
        seen.add(id(info))
        record = info['media_done']
        paths = info['media_paths']
        # Every path of the file is from one walk, so each is the same root
        # spelling and its relative path: cut off, not `relpath`'s normalising
        # (which `unmanaged`'s quick key then takes too).
        r0 = record['path']
        cut = len(paths[0]) - len(r0)
        prefix = paths[0][:cut] if cut > 0 and paths[0].endswith(r0) else None
        rels = [r0] + [p[cut:] if prefix is not None and p.startswith(prefix)
                       else os.path.relpath(p, root) for p in paths[1:]]
        held = [not unmanaged(r) for r in rels]
        if not any(held) or all(held):
            continue

        def excluded(i):
            return bool(compiled_exclusions is not None and compiled_exclusions.match(
                paths[i], rels[i], os.path.basename(paths[i])))
        if not held[0]:
            i = held.index(True)
            record['path'] = rels[i]
            record['excluded'] = excluded(i)
            if record.pop('unmanaged', None) and counts is not None:
                counts['unmanaged'] -= 1
            if 'dedupe_paths' in record:
                extra = _dedupe_paths([paths[i]] + paths[:i] + paths[i + 1:])
                if extra:
                    record['dedupe_paths'] = extra
                else:
                    del record['dedupe_paths']
        if record['excluded']:
            continue
        extra = [paths[i] for i in range(len(paths)) if not held[i] and not excluded(i)]
        if extra:
            record['extra_links'] = extra
            if counts is not None:
                counts['extra_links'] = counts.get('extra_links', 0) + 1


def _media_root_names(media_files_data):
    """Lower-cased names of the directories at the top of the media library.

    The C7 half of both folder-rule tests (Triage's `_mark_whole_torrents` and
    Cleanup's `_mark_cleanup_folders`): a one-segment folder sharing its name
    with one of these matches *both* walks, because `_matches_prefix` matches a
    prefix anywhere in the path. One computation, two consumers.
    """
    return {p.split('/', 1)[0].lower()
            for p in (str(m.get('path') or '').replace('\\', '/') for m in media_files_data)
            if '/' in p}


# Precedence when a candidate folder is refused for more than one reason: the
# most fundamental answer is the one the page shows.
_FOLDER_REFUSAL_RANK = {'unverified': 1, 'live_torrent': 2, 'not_established': 3, 'media_root': 4}


def _mark_cleanup_folders(torrent_files_data, media_files_data, extra_paths=(), leftovers=()):
    """Stamp the folder a Cleanup exclusion rule may name (C16 + Cleanup's C7).

    Cleanup groups orphans at `dir_segs[:2]`, and a fully selected group can be
    excluded with one subtree rule. That rule used to be offered by **depth**
    (`loose` below two segments), and nothing tested whether anything *other*
    than orphans lived under the folder. So one stray orphan inside a live
    torrent's release folder — a sample a repack dropped — made a one-file group
    whose rule hid the live torrent (C16, TRIAGE T6's bug on the side Phase 5 did
    not fix). Depth also refused one-segment release
    folders, torrents saved with no category directory.

    **The field name is Triage's, deliberately: `excl_folder`** — one name, one
    meaning, *the folder a rule for this row may name*. Orphans are never
    `_is_triage_relevant` (they carry no hash), so the two stamps cannot
    collide. The candidate is the group folder, and it is safe only when:

    1. **Exclusivity** — every *non-excluded* torrent-tree path under it belongs
       to an orphan. Tested over **paths**, not records: a live cross-seed's
       second hardlink sits on no record (`extra_paths`). An excluded record
       does not disqualify — a folder rule cannot hide what is hidden, which is
       what keeps a tombstone from blocking it (see `_mark_whole_torrents`). A
       live inode's extra path is treated as not excluded, since only its first
       path's flag is known. An `unverified` orphan disqualifies it too: it may
       be a live torrent's file.
    2. **Not a media-tree root name**, at one segment (C7).

    Phase 5 recorded that "an orphan has no torrent to test exclusivity
    against". True of Triage's hash-owned test and not of the property:
    exclusivity against the *folder* is testable here, where every path is
    visible — so ROADMAP's "small persisted set" of media-root names is not
    needed either, because the audit has the media list in hand.

    Positive evidence only. `excl_folder` when safe; otherwise `excl_refused`
    (`media_root` | `live_torrent` | `unverified` | `not_established`) so the
    page can say why. **Absent both, the page falls back to per-file rules** —
    a database whose last audit predates these fields looks exactly like that.
    Written only on non-excluded orphans and on `leftovers` (C17's rows, which
    ride their carriers' records), and `O(paths × 2)` dict lookups. A leftover
    path refuses nothing: it is no torrent's, and since the walk names a record
    after its first *claimed* path, a rule over it cannot hide the live file.
    """
    rows = [r for r in torrent_files_data
            if r.get('status') == 'Orphaned' and not r.get('excluded')] + list(leftovers)
    candidates = {}
    for r in rows:
        segs = str(r.get('path') or '').replace('\\', '/').split('/')[:-1]
        if segs:
            candidates.setdefault('/'.join(segs[:2]), None)
    if not candidates:
        return

    def refuse(path, reason):
        segs = str(path or '').replace('\\', '/').split('/')[:-1]
        for k in (1, 2):
            if len(segs) < k:
                break
            folder = '/'.join(segs[:k])
            if folder in candidates:
                cur = candidates[folder]
                if cur is None or _FOLDER_REFUSAL_RANK[reason] > _FOLDER_REFUSAL_RANK[cur]:
                    candidates[folder] = reason

    for r in torrent_files_data:
        if r.get('excluded'):
            continue
        if r.get('status') != 'Orphaned':
            refuse(r.get('path'), 'live_torrent')
        elif r.get('unverified'):
            for p in [r.get('path')] + list(r.get('other_paths') or []):
                refuse(p, 'unverified')
    for r in leftovers:
        if r.get('unverified'):
            for p in [r.get('path')] + list(r.get('other_paths') or []):
                refuse(p, 'unverified')
    for rel, unclaimed in extra_paths:
        if rel is None:
            for folder in candidates:
                if candidates[folder] is None:
                    candidates[folder] = 'not_established'
            break
        if not unclaimed:
            refuse(rel, 'live_torrent')

    media_roots = _media_root_names(media_files_data)
    for folder in candidates:
        if '/' not in folder and folder.lower() in media_roots:
            candidates[folder] = 'media_root'

    for r in rows:
        segs = str(r.get('path') or '').replace('\\', '/').split('/')[:-1]
        if not segs:
            continue
        folder = '/'.join(segs[:2])
        reason = candidates.get(folder)
        if reason is None:
            r["excl_folder"] = folder
        else:
            r["excl_refused"] = reason


def torrent_record_key(record):
    """The registration a torrent-file record belongs to, or None (S05).

    Triage's rows, its badge (`count_triage_items`) and the two audit stamps that
    describe a row (`_stamp_torrent_files`, `_mark_whole_torrents`) all group
    records into torrents, and all four grouped by **hash**. The same torrent on
    two qui instances at two save paths then became one row carrying both
    instances' files and the first instance's id — verified as one registration,
    removed as one, and listing the other's files as going with it. The key is
    `sources.registration_key`, which is the bare hash on qbit and on any record
    with no instance, so a one-client install groups exactly as it did.

    **`dead_registration_hashes` deliberately stays keyed by hash.** Its set is
    persisted in `ns_progress['last_dead_regs']` and diffed on the next scan, so
    changing the spelling would read every stored hash as retired and pay a
    one-off burst of shovel credit for nothing. The cost of leaving it is that two
    registrations of one dead hash retire as one — a missed point, never a false one.
    """
    h = record.get('hash')
    return sources.registration_key(record.get('instance_id'), h) if h else None


def _stamp_torrent_files(row_records, files_of):
    """`torrent_files` — how many files a torrent has, where its Triage row shows fewer (T5).

    A Triage row lists a subset: a partially imported torrent contributes only
    its not-imported files, and an excluded file never appears. The delete
    beside the row removes the whole torrent, so the row says "10 of 18 files".
    Counted here because only the audit sees every record of a hash — the
    compact `triage` row does not carry the rest. The torrent's *size* comes
    live from verify instead (`sources.fetch_torrent_details`' `size`).

    **Sparse**: written only on row records whose torrent has more files than
    the row shows — a fraction of the Triage pile, which is itself a fraction
    of the library. "Files" is what the audit walked for that hash, so a path a
    healthier cross-seed claims is counted on that torrent, not this one.
    """
    not_imported, dead_seed = {}, {}
    for r in row_records:
        bucket = not_imported if _is_not_imported_torrent(r) else dead_seed
        key = torrent_record_key(r)
        bucket[key] = bucket.get(key, 0) + 1
    for r in row_records:
        h = torrent_record_key(r)
        shown = not_imported.get(h) or dead_seed.get(h, 0)
        if files_of.get(h, 0) > shown:
            r['torrent_files'] = files_of[h]


# A scene sample clip, which the arrs reject on import (`Sample`). Read off the
# file's own name or the folder it sits in, never the whole path, so a release
# folder named for a film called *Sample* doesn't make every file under it one.
_SAMPLE_NAME_RE = re.compile(r'(?:^|[ .\-_])sample(?:[ .\-_]|$)', re.IGNORECASE)
_SAMPLE_DIRS = frozenset({'sample', 'samples'})


def _is_video_path(path):
    # From the last dot: one with a separator after it is in a folder name, and
    # the slice then holds a `/` and matches nothing — the same answer splitext
    # gives, without splitting the path.
    path = path or ''
    return path[path.rfind('.'):].lower() in VIDEO_EXTENSIONS


def _is_sample_path(path):
    path = path or ''
    if 'sample' not in path.lower():     # nearly every video: one substring test
        return False
    segs = path.replace('\\', '/').rsplit('/', 2)
    if len(segs) > 1 and segs[-2].lower() in _SAMPLE_DIRS:
        return True
    return bool(_SAMPLE_NAME_RE.search(posixpath.splitext(segs[-1])[0]))


def _is_sidecar_candidate(r):
    """Not imported, and not media an arr would import: `_mark_sidecars`' pass 1."""
    if (r.get('imported') or not r.get('hash') or r.get('excluded') or r.get('incomplete')
            or r.get('status') == 'Orphaned'):
        return False
    path = r.get('path')
    return not _is_video_path(path) or _is_sample_path(path)


def _mark_sidecars(torrent_files_data, candidates=None):
    """`sidecar` — a file of a torrent whose video is in the library, that no arr imports (TRIAGE T19).

    An `.nfo`, `.txt`, `.jpg` or `.srt` beside a film, or the release's sample
    clip. Sonarr and Radarr import the video and leave these where they are, so
    every one read as *not imported* — and "not imported" is the Triage pile, so
    nearly every scene release in a library was a Triage row, listing its
    24 KB `.nfo` under "Same quality as library" with a remove beside it. The
    verdict came off the `.nfo`'s own name (a row with no video takes its
    largest file), which parsed as the very film the library holds, hardlinked
    from this torrent. A dead seed fared worse: its `.nfo` made it a
    not-imported torrent, which outranks the dead seed, so the safest removal
    Triage has read as *Unregistered — not imported*.

    The way out the page offered was an `ext:nfo` exclusion chip, and an
    exclusion is global: it also hides a stray `.nfo` no torrent claims, which
    is a Cleanup orphan (issue #26 — a user's `ext:txt`, added to quiet Triage,
    hid exactly the stray file Cleanup existed to find).

    **The evidence is the torrent's own video in the library**, judged per
    registration — `(instance_id, hash)`, the pair `torrent_record_key` spells:
    a torrent with nothing imported is still a Triage row with every file on
    it, and a torrent with no video at all (music, books) still reads as not
    imported, which is what Triage's extension chips are for. A sample is a
    video by extension, so it is named separately. Positive evidence only: a
    record with no hash, or a database from before this stamp, reads as not
    imported, as it always did.

    `imported` stays false — the file has no library link, and the change log's
    "newly imported" diff reads that flag. Sparse, like `incomplete`: written
    only on the records it describes.

    It runs on every scan, so its cost is measured (`.internal/sidecar_bench/`).
    Pass 1 is `_is_sidecar_candidate`, which `_assemble_records` runs inside its
    own loop on the files that aren't imported and passes in as `candidates`:
    a library with nothing to stamp then pays nothing past that. In pass 2 a
    registration's imported files are tested only until one is a video. A first
    version tested every imported file's name, which cost 0.6 s per 590,000
    records on a library where every torrent has an `.nfo`.
    """
    if candidates is None:
        candidates = [r for r in torrent_files_data if _is_sidecar_candidate(r)]
    if not candidates:
        return
    want = {}
    for r in candidates:
        want.setdefault(r['hash'], set()).add(r.get('instance_id'))
    # Pass 2 — which of those registrations has a video in the library. One
    # leaves `want` at its first video, and the pass ends when none is left.
    held = set()
    for r in torrent_files_data:
        if not r.get('imported'):
            continue
        insts = want.get(r.get('hash'))
        if insts is None:
            continue
        inst = r.get('instance_id')
        if inst not in insts:
            continue
        path = r.get('path')
        if _is_video_path(path) and not _is_sample_path(path):
            h = r['hash']
            held.add((inst, h))
            insts.discard(inst)
            if not insts:
                del want[h]
                if not want:
                    break
    for r in candidates:
        if (r.get('instance_id'), r['hash']) in held:
            r['sidecar'] = True


# A registration's imported states in `_mark_whole_torrents`' pass 1, as bits.
# _REG_UNFINISHED is the suggestions' own: the registration's first record is
# excluded or not known to be complete, so it's no evidence about its folder.
_REG_IMPORTED, _REG_NOT_IMPORTED, _REG_UNFINISHED = 1, 2, 4
_REG_STATES = _REG_IMPORTED | _REG_NOT_IMPORTED
# A folder's not-imported copies kept for the library test, at most: one in
# the library is enough to refuse the folder.
_FOLDER_COPIES_MAX = 50


def _top_and_category(r):
    """`(top-level torrent folder, client category)` of a torrent record; the
    folder is '' for a file at the torrent root."""
    path = r.get('path') or ''
    i = path.find('/')
    j = path.find('\\')
    if j >= 0 and (i < 0 or j < i):
        i = j
    return (path[:i] if i > 0 else '', r.get('category') or '')


def _tally_torrent_folders(folders, reg_where, states, copies):
    """Fill `folders` with `{top: {torrents, finished, imported, categories,
    copies}}` from pass 1's registrations: how many own records under the
    folder, how many of those are finished and have nothing in the library, how
    many have something in it, the client categories they use (at most four),
    and the duplicate paths of their not-imported files (`_FOLDER_COPIES_MAX`).
    Per registration, never per file."""
    for h, (top, cat) in reg_where.items():
        t = folders.get(top)
        if t is None:
            t = folders[top] = {'torrents': 0, 'finished': 0, 'imported': 0,
                                'categories': set(), 'copies': []}
        b = states[h]
        t['torrents'] += 1
        if b & _REG_IMPORTED:
            t['imported'] += 1
        elif not b & _REG_UNFINISHED:
            t['finished'] += 1
        if cat and len(t['categories']) < 4:
            t['categories'].add(cat)
    for h, dups in copies:
        t = folders[reg_where[h][0]]
        if len(t['copies']) < _FOLDER_COPIES_MAX:
            t['copies'].append(dups)


def _mark_whole_torrents(torrent_files_data, media_files_data, folders=None):
    """Stamp the two facts Triage needs to build a folder exclusion safely (T6).

    `folders`, when a dict, is filled with each top-level torrent folder's
    registrations for the exclusion suggestions (`torrent_folder_tally`): pass 1
    already visits every record by registration, so the tally costs one lookup
    a registration, not a pass of its own.

    `whole_torrent` — the torrent is *homogeneous*, every file in the same
    imported state, so the Triage row covers all of it. A partially-imported
    torrent contributes only its not-imported files to Triage, so from there it
    looks whole, while its common folder is the release folder that also holds
    the imported ones. Excluding that folder drops files from the walk that were
    never the problem, and they leave the health score with them. A sidecar
    (`_mark_sidecars`) has no say: it is on no row and counts as nothing, so a
    dead seed's `.nfo` doesn't cost it the folder rule.

    `excl_folder` — the folder that is actually safe to exclude as a subtree, or
    absent. **This replaced a "≥2 path segments" rule, which was a proxy for the
    real question and measurably the wrong one.** The reference install has
    torrents saved with no category directory at all, so their release folder
    sits one segment deep; the depth rule refused it and fell back to nine
    per-file rules of ~205 characters each — which the 200-character config cap
    then refused, while the confirm dialog told the user to select the release
    folder, the very thing the rule had just declined to do. A dead end, found
    by `.internal/probe_m_remaining.py --only phase5` on real data.

    The two properties the depth rule was standing in for, now tested directly:

    1. **Exclusivity** — nothing outside this torrent lives under the folder.
       That is what stops `movies/` (a category dir holding many unrelated
       torrents) being offered, and it holds whatever the depth is.
    2. **Not a media-tree root name** — the C7 half. A one-segment folder that
       shares its name with a directory at the top of the media library matches
       *both* walks, because `_matches_prefix` matches a prefix anywhere in the
       path. Deeper folders cannot collide that way, so the test only applies at
       one segment. The residual §0.5 records stays as recorded and accepted: an
       install whose library folders carry the release name (no arr rename) can
       still be matched by a release-folder pattern.

    Three deliberate choices:

    - **Positive evidence, not a "partial" flag.** An absent stamp means "not
      established" and falls back to per-file exact rules. Absence must never
      read as "safe" — that is R1 one layer up, and a database whose last audit
      predates these fields has exactly that absence.
    - **Written only on records Triage can act on** (`_is_triage_relevant`, the
      same subset the compact row keeps). A field on every torrent-file record
      multiplies across every file of every torrent and grows `files_json` —
      the rule `seeding_time`, `dead_siblings` and `incomplete` all follow.
    - **Path collection is bounded by the Triage pile, not by the library.**
      Pass 1 accumulates only booleans; only hashes that survive it collect
      their paths. The exclusivity walk that follows is dict lookups with no
      accumulation, so this stays O(files x depth) in time and O(pile) in space
      on a library where the pile is a fraction of a percent of the records.
    """
    # Pass 1 — homogeneity, which hashes Triage can act on at all, and how many
    # files each torrent has against how many its Triage row will show.
    #
    # A registration's imported states are bits, not a set: _REG_IMPORTED for
    # a file in the library, _REG_NOT_IMPORTED for one that isn't and isn't a
    # sidecar (which has no say), so homogeneous is exactly one of the two. A
    # set was 216 bytes a registration at the scan's peak (2026-11-20).
    imported_states, relevant = {}, set()
    files_of, row_records = {}, []
    # The exclusion suggestions' half: a registration's folder and category off
    # its first record, one shared tuple per pair, so the dict holds no string
    # of its own; and a not-imported file's copies, which the tally reads.
    reg_where = {} if folders is not None else None
    pairs, copies = {}, []
    # Keyed by registration (`torrent_record_key`, S05), which is the hash
    # wherever a torrent is registered once.
    for r in torrent_files_data:
        h = torrent_record_key(r)
        if not h:
            continue
        b = imported_states.get(h)
        if b is None:
            b = 0
            if reg_where is not None:
                where = _top_and_category(r)
                reg_where[h] = pairs.setdefault(where, where)
                if r.get('excluded') or r.get('incomplete') or r.get('completion_unknown'):
                    b = _REG_UNFINISHED
        if r.get('imported'):
            b |= _REG_IMPORTED
        elif not r.get('sidecar'):
            b |= _REG_NOT_IMPORTED
            if reg_where is not None and r.get('duplicate_paths'):
                copies.append((h, r['duplicate_paths']))
        imported_states[h] = b
        files_of[h] = files_of.get(h, 0) + 1
        if _is_triage_relevant(r):
            relevant.add(h)
            if _is_not_imported_torrent(r) or _is_dead_seed_torrent(r):
                row_records.append(r)
    _stamp_torrent_files(row_records, files_of)
    del row_records, files_of
    if reg_where is not None:
        _tally_torrent_folders(folders, reg_where, imported_states, copies)
        del reg_where, pairs, copies
    whole = {h for h in relevant if (imported_states[h] & _REG_STATES) in (_REG_IMPORTED, _REG_NOT_IMPORTED)}
    if not whole:
        return

    # Pass 2 — the candidate folder per whole hash: its files' deepest common
    # directory. Only these hashes' paths are held, which is what bounds this.
    segs_by_hash = {}
    for r in torrent_files_data:
        h = torrent_record_key(r)
        if h in whole:
            segs_by_hash.setdefault(h, []).append(
                str(r.get('path') or '').replace('\\', '/').split('/')[:-1])
    candidates = {}                       # folder -> owning hash, or None if shared
    for h, seg_lists in segs_by_hash.items():
        if any(not s for s in seg_lists):     # a file at the torrent-tree root
            continue
        common = seg_lists[0]
        for segs in seg_lists[1:]:
            i = 0
            while i < len(common) and i < len(segs) and common[i] == segs[i]:
                i += 1
            common = common[:i]
        if not common:
            continue
        folder = '/'.join(common)
        if folder in candidates and candidates[folder] != h:
            candidates[folder] = None
        else:
            candidates.setdefault(folder, h)
    del segs_by_hash

    # Pass 3 — exclusivity. One walk of every record, dict lookups only: any
    # candidate folder with a file from another torrent under it is disqualified.
    #
    # An already-excluded file does not disqualify anything: a folder rule cannot
    # hide what is hidden. That matters more than it sounds — a filesystem
    # tombstone left in a release folder by an interrupted move is excluded (see
    # media_server_exclusions.TOMBSTONE_PATTERNS) and would otherwise block the
    # real torrent's folder-level exclusion for as long as the handle stayed open.
    for r in torrent_files_data:
        if r.get('excluded'):
            continue
        h = torrent_record_key(r)
        segs = str(r.get('path') or '').replace('\\', '/').split('/')[:-1]
        for i in range(1, len(segs) + 1):
            folder = '/'.join(segs[:i])
            owner = candidates.get(folder)
            if owner is not None and owner != h:
                candidates[folder] = None

    # Pass 4 — the C7 half, which only bites at one segment.
    media_roots = _media_root_names(media_files_data)
    safe = {}
    for folder, owner in candidates.items():
        if owner is None:
            continue
        if '/' not in folder and folder.lower() in media_roots:
            continue
        safe[owner] = folder

    for r in torrent_files_data:
        h = torrent_record_key(r)
        if h in whole and _is_triage_relevant(r):
            r["whole_torrent"] = True
            if h in safe:
                r["excl_folder"] = safe[h]


# ---------------------------------------------------------------------------
# Health metrics
# ---------------------------------------------------------------------------

# Filename markers for a 2160p release. Substring tests, not a regex: this runs
# once per media file on libraries that reach eight figures, and the cheapest
# thing that is right most of the time wins. A folder called "4K Movies" marks
# everything beneath it, which is a false positive only in the sense that it is
# probably true.
_UHD_MARKERS = ('2160p', 'uhd', '4k')


def _library_shape(scoring_media):
    """Two 'what you have' facts that are not the library's size.

    * `title_count` — distinct release folders, at the same two-segment depth
      Cleanup groups orphans at (a category dir is never a title on its own).
    * `uhd_bytes` — bytes held at 2160p, the one library-shape number a
      workflow can move without buying a disk (Backfill and Trumped both
      raise it in place).

    Titles are counted into a set of *hashes* rather than strings: exact enough
    for a useless prize, and a set of ints on a 100k-title library is a few MB
    against the tens it would otherwise hold in path strings.
    """
    title_keys = set()
    uhd_bytes  = 0
    for f in scoring_media:
        path = f.get('path') or ''
        if not path:
            continue
        parts = path.replace('\\', '/').split('/')
        title_keys.add(hash('/'.join(parts[:2]) if len(parts) > 1 else parts[0]))
        low = path.lower()
        for marker in _UHD_MARKERS:
            if marker in low:
                uhd_bytes += f.get('size', 0) or 0
                break
    return {'title_count': len(title_keys), 'uhd_bytes': uhd_bytes}


# Details a scan measures that `process_health_metrics` cannot derive from the
# stored lists: seeding time comes from the client, the oldest media file from
# the walk's own stat calls, the folders whose file list didn't load from the
# source layer (C26). The config-save recompute rebuilds the dashboard
# from the lists alone and **carries these forward** — it dropped them until
# Phase 14, so Rounds' Atlas, Old Faithful and Provenance tiles read 0 from a
# config save until the next scan. (`dedupe_group_count` is recomputed there
# instead, from the lists the recompute already holds.)
SCAN_ONLY_DETAILS = ('seed_byte_secs', 'max_seed_secs', 'oldest_media_age_days',
                     'cleanup_unchecked_count', 'empty_folder_count', 'empty_folders_unknown',
                     'disk_space', 'unmanaged_check', 'unmanaged_count', 'extra_link_count')


# ---------------------------------------------------------------------------
# The library map (the dashboard's treemap, 2026-11-09)
# ---------------------------------------------------------------------------
#
# The disk as root → top-level folder → title, each title's bytes split by the
# workflow that acts on them. **Linked bytes are counted once, in the library**:
# a torrent-tree record with a library link is the same inode the library side
# already counted, so the torrent root holds only what isn't linked. The states
# are in the four dashboard cards' order, and the frontend's file-level view
# (`libraryMapRules.js`, `stateOfMedia` / `stateOfTorrent`) is the same rule in
# JavaScript, so the two views of a file can't disagree.
#
# **A dead seed is a library state** (2026-11-11): a library file linked to a
# torrent its tracker has deleted (`_is_dead_seed_torrent`). Its bytes are the
# library file's, drawn once, there; Triage removes the torrent and its torrent-
# side link, and the file turns Not seeded for Backfill. It was drawn Linked,
# which looked healthy, and Triage's rows were on no tile. Appended last, so a
# version 1 row's six sums keep their places.
#
# **Unmanaged is a library state** (2026-11-14): a library file that isn't
# seeded and that no arr holds (`stamp_unmanaged`, the scan's stamp). It was
# drawn Not seeded, and a click opened Backfill on nothing: a second copy
# of a movie in a release-named folder beside Radarr's own, a show folder
# whose episodes Sonarr tracks none of, a film's extras. No workflow acts on it,
# so it's in no workflow's colour and no gap total. Appended last, so a
# version 2 row's seven sums keep their places.
#
# **A library sidecar is Other** (2026-11-20): an unseeded library file that
# isn't a video (a Bazarr subtitle, a media server's .nfo or artwork) and that
# an arr holds a file beside. Backfill can't search one (B9), so drawn Not
# seeded it was a gap the sizing rules raised to a visible stripe on every title
# that had one: one 60 KB subtitle per title took the whole floor budget. It's
# the Unmanaged stamp's own test (`unmanaged_test`: a video by its extension,
# anything else by its folder), so the two can't disagree, and an unmanaged
# folder's sidecars stay Unmanaged. Same row format, so still version 3.
MAP_LINKED, MAP_UNSEEDED, MAP_ORPHANED, MAP_NOT_IMPORTED, MAP_COPY, MAP_OTHER, MAP_DEAD_SEED, MAP_UNMANAGED = range(8)
MAP_STATES = 8
# Titles kept by name, largest first. The rest fold into one tile per folder:
# a title under a pixel draws nothing, and the row stays small on a library
# with tens of thousands of titles.
LIBRARY_MAP_TITLES_MAX = 2000


def _map_video(path):
    """Whether a library path is a video by its extension, as `unmanaged_test`
    reads one: the text from the name's last dot, a dot that opens the name not
    counting. `libraryMapRules.js`' `isVideo` is the same rule."""
    dot = path.rfind('.')
    return dot > max(path.rfind('/'), path.rfind('\\')) + 1 and path[dot:].lower() in VIDEO_EXTENSIONS


def _map_state_media(f, dead=None):
    """`dead`: the `file_id`s of dead seeds' torrent records, as `library_map_row` reads them."""
    if f.get('linked_paths'):
        return MAP_DEAD_SEED if dead and f.get('file_id') in dead else MAP_LINKED
    if f.get('duplicate_paths'):
        return MAP_COPY
    if f.get('unmanaged'):
        return MAP_UNMANAGED
    return MAP_UNSEEDED if _map_video(f.get('path') or '') else MAP_OTHER


def stamp_unmanaged(media_files, media_root, managed):
    """Stamp `unmanaged: True` on each unseeded library file no arr holds; the count.

    Unseeded as the map reads it (`_map_state_media`): not excluded, no link,
    no copy. `managed` is `arr.fetch_arr_managed_paths`' `ManagedPaths`, matched on
    `arr.media_path_key` of the file's full path, which is Backfill's own test,
    so a video stamped here is exactly one Backfill can't search, and one left
    Not seeded is one it can. **Anything else follows its folder**: no arr
    lists a subtitle, a poster or an .nfo, so one is unmanaged only where no
    arr holds a file beside it. Matched alone, every sidecar of a Radarr movie
    would have been a grey sliver saying it was in no arr. Sparse: a file that
    isn't stamped has no key, so the record costs nothing more. Never called
    without a whole answer from every arr (R1). The scan stamps in
    `_assemble_records`, by the same `unmanaged_test`.
    """
    unmanaged = unmanaged_test(managed, media_root)
    n = 0
    for f in media_files:
        if f.get('linked_paths') or f.get('duplicate_paths') or f.get('excluded'):
            continue
        if unmanaged(f.get('path') or ''):
            f['unmanaged'] = True
            n += 1
    return n


def unmanaged_test(managed, media_root):
    """`unmanaged(path)` for a library path: does no arr hold it? (`stamp_unmanaged`)

    A video by its own path, anything else by its folder. The key is
    `media_path_key` of the full path, Backfill's; for a path the walk wrote
    (`os.path.relpath`'s, already normal, no backslash) that's the normalised
    root and the path joined, so it's built without `normpath`: at 650,000
    files that was half the stamp's time. Anything else takes the long way.
    """
    root = media_path_key(media_root)
    prefix = '' if root == '.' else (root if root.endswith('/') else root + '/')

    def unmanaged(rel):
        if rel and rel[0] != '/' and '\\' not in rel:
            key = prefix + rel
        else:
            key = media_path_key(rel if os.path.isabs(rel) else os.path.join(media_root, rel))
        # The extension as `splitext` reads it for any real file name, without
        # its Python-level loop.
        dot = key.rfind('.')
        if dot > key.rfind('/') + 1 and key[dot:].lower() in VIDEO_EXTENSIONS:
            return key not in managed
        return not managed.holds_folder_of(key)
    # What a full path is relative to, for `_mark_extra_links`.
    unmanaged.root = media_root
    return unmanaged


def _map_state_torrent(f):
    """An unlinked torrent-tree record's state. Never called for a linked one."""
    if f.get('status') == 'Orphaned':
        return MAP_ORPHANED
    # An unfinished download is nobody's to act on yet (T4), and a sidecar of an
    # imported torrent isn't "not imported" (T19), so both are Other, as the
    # Not Imported card and Triage read them.
    if not f.get('imported') and not f.get('sidecar') and not f.get('incomplete'):
        return MAP_NOT_IMPORTED
    if f.get('duplicate_paths'):
        return MAP_COPY
    return MAP_OTHER


def _map_key(path):
    """A root-relative path up to its second slash: its title's key."""
    if '\\' in path:
        path = path.replace('\\', '/')
    i = path.find('/')
    j = path.find('/', i + 1) if i >= 0 else -1
    return path[:j] if j > 0 else path


def _map_title(path):
    """`(top-level folder, title)` of a root-relative path. A title is the folder
    below the top-level one, or the file itself when it sits directly in it; a
    file at the root has no folder (`''`)."""
    if '\\' in path:
        path = path.replace('\\', '/')
    parts = path.split('/', 2)
    if len(parts) == 1:
        return '', parts[0]
    return parts[0], parts[1]


def dead_seed_keys(torrent_files):
    """`{file_id: the torrent's title key}` for every dead seed among `torrent_files`
    (`_is_dead_seed_torrent`, linked): what the library map draws as MAP_DEAD_SEED,
    on the library file sharing the inode. The scan passes its Triage subset,
    which holds every dead seed, so this reads a few records rather than all."""
    return {f['file_id']: _map_key(f.get('path') or '') for f in torrent_files
            if f.get('tracker_health') == 'unregistered' and f.get('linked_paths') and f.get('file_id')
            and _is_dead_seed_torrent(f)}


# A full-disc rip's index file, in the folder the disc-rip preset excludes
# (`BDMV`, `VIDEO_TS`), which is one per disc: BDMV/BACKUP holds a second
# index.bdmv, and VIDEO_TS.BUP is the backup's. `_DISC_TAILS` is the one test
# every unlinked torrent file pays, a C-level `endswith`.
_DISC_TAILS = ('.bdmv', '.BDMV', '.ifo', '.IFO')
_DISC_INDEX = (('/bdmv/index.bdmv', 'bluray'), ('/video_ts/video_ts.ifo', 'dvd'))


def _count_disc(discs, root, path):
    p = '/' + path.lower()
    for tail, kind in _DISC_INDEX:
        if p.endswith(tail):
            per = discs.get(kind)
            if per is None:
                per = discs[kind] = {'library': 0, 'torrents': 0}
            per[root] += 1
            return


def library_map_row(media_files, torrent_files, titles_max=LIBRARY_MAP_TITLES_MAX, dead=None,
                    discs=None):
    """The library map's compact row: `{version, folders, titles, folded}`.

    `discs`, when a dict, is filled with the full-disc rips the map passed on
    the way (`{'bluray' | 'dvd': {'library': n, 'torrents': n}}`, one per disc
    folder) for the exclusion suggestions: an out-parameter like the walk's
    `walk_report`, read only off files that aren't linked or excluded, which is
    where a rip the preset would hide sits, so a linked file pays nothing.

    * `folders` — `[root, name]`, root `library` or `torrents`.
    * `titles`  — `[folder index, name, files, b0 … b7]`, one byte sum per state
      (`MAP_*`), the `titles_max` largest. A library title holding a dead seed
      adds the dead torrent's own folder (`category/release`) last, which is
      what Triage's search matches: its rows are torrents, named as the client
      names them, never as the library does.
    * `folded`  — `[folder index, titles, files, b0 … b7]`, every other title of
      that folder in one.

    Version 3 (2026-11-14) added the eighth state, MAP_UNMANAGED, read off the
    scan's `unmanaged` stamp; version 2 (2026-11-11) the seventh, MAP_DEAD_SEED.
    A version 2 row has seven sums and a version 1 row six and no search, and
    the frontend reads all three. `dead` is `dead_seed_keys`' answer, worked out
    here when not given.

    Excluded files are left out, as the score leaves them out. Holds names, so it
    is its own file_results row, served by `/api/library_map` and never part of
    the summary or the debug report.
    """
    # Runs over every record of both trees each scan, so it's written for that:
    # a title's key is the path up to its second slash (one slice, not a split
    # into parts), the media state is inline, and the torrent side's commonest
    # case, a linked file, leaves first. 1.24 s → see .internal/dash_bench/.
    #
    # A dead seed is drawn on the library file it shares an inode with, joined
    # on `file_id` (device and inode, so no path spelling can miss). The scan
    # hands `dead` in from its Triage subset, so neither pass checks a tracker,
    # and with no dead seed the library pass is the loop it always was. Finding
    # them is one membership test per library file, only while there's one to
    # find: at 650,000 files, +0.002 s with none and +0.021 s with 1,247
    # (Linux, .internal/dash_bench/deadseed.py).
    if dead is None:
        dead = dead_seed_keys(torrent_files)
    #
    # A title's files arrive together (the walk lists a folder at a time), so
    # each loop tries the last title first: a path under its key and a slash is
    # that title, one `startswith` in place of two finds, a slice and a lookup.
    # Any other path works its key out as before. That's what pays for reading
    # an unseeded library file's extension (2026-11-20, dash_bench/suggestions.py).
    lib, tor, search = {}, {}, {}
    prefix, row = None, None
    for f in media_files:
        if f.get('excluded'):
            continue
        path = f.get('path') or ''
        if '\\' in path:
            path = path.replace('\\', '/')
        if prefix is None or not path.startswith(prefix):
            i = path.find('/')
            j = path.find('/', i + 1) if i >= 0 else -1
            key = path[:j] if j > 0 else path
            row = lib.get(key)
            if row is None:
                row = lib[key] = [0, 0, 0, 0, 0, 0, 0, 0, 0]   # files, then MAP_STATES sums
            prefix = key + '/'
        row[0] += 1
        # 1 + MAP_LINKED / MAP_COPY / MAP_UNMANAGED / MAP_UNSEEDED / MAP_OTHER,
        # as `_map_state_media`. The stamp is read only on an unseeded file, and
        # the extension (`_map_video`, inline) only on one the stamp left.
        if f.get('linked_paths'):
            row[1] += f.get('size') or 0
        elif f.get('duplicate_paths'):
            row[5] += f.get('size') or 0
        elif f.get('unmanaged'):
            row[8] += f.get('size') or 0
        else:
            # An extension as written, nearly always lower case, is one lookup;
            # anything else takes `_map_video`'s whole test (any case, and a
            # dot that opens the name, or none at all, is no extension).
            dot = path.rfind('.')
            ext = path[dot:]
            if ext in VIDEO_EXTENSIONS and dot > 0 and path[dot - 1] != '/':
                row[2] += f.get('size') or 0
            else:
                ext = ext.lower() if dot > path.rfind('/') + 1 else ''
                if ext in VIDEO_EXTENSIONS:
                    row[2] += f.get('size') or 0
                else:
                    row[6] += f.get('size') or 0
                    if discs is not None and (ext == '.bdmv' or ext == '.ifo'):
                        _count_disc(discs, 'library', path)
    if dead:
        # One membership test a record, in a comprehension; the rest runs on
        # the few it finds.
        for f in [f for f in media_files if f.get('file_id') in dead]:
            q = dead[f['file_id']]
            if not f.get('linked_paths') or f.get('excluded'):
                continue
            key = _map_key(f.get('path') or '')
            row = lib[key]
            size = f.get('size') or 0
            row[1] -= size
            row[1 + MAP_DEAD_SEED] += size
            if key not in search:
                search[key] = q
    prefix = None
    for f in torrent_files:
        if f.get('linked_paths') or f.get('excluded'):
            continue
        path = f.get('path') or ''
        if '\\' in path:
            path = path.replace('\\', '/')
        if prefix is None or not path.startswith(prefix):
            i = path.find('/')
            j = path.find('/', i + 1) if i >= 0 else -1
            key = path[:j] if j > 0 else path
            row = tor.get(key)
            if row is None:
                row = tor[key] = [0, 0, 0, 0, 0, 0, 0, 0, 0]
            prefix = key + '/'
        row[0] += 1
        row[1 + _map_state_torrent(f)] += f.get('size') or 0
        if discs is not None and path.endswith(_DISC_TAILS):
            _count_disc(discs, 'torrents', path)
    # Sorted in place, largest first, without a second copy of either dict.
    items = [('library', key, row) for key, row in lib.items()]
    del lib
    items.extend(('torrents', key, row) for key, row in tor.items())
    del tor
    items.sort(key=lambda it: -sum(it[2][1:]))
    folders, fidx, out, folded = [], {}, [], {}
    for root, key, row in items:
        folder, title = _map_title(key)
        fk = (root, folder)
        fi = fidx.get(fk)
        if fi is None:
            fi = fidx[fk] = len(folders)
            folders.append([root, folder])
        if len(out) < titles_max:
            q = search.get(key) if root == 'library' else None
            out.append([fi, title, *row, q] if q else [fi, title, *row])
        else:
            agg = folded.get(fi)
            if agg is None:
                agg = folded[fi] = [0] * (2 + MAP_STATES)
            agg[0] += 1
            for i, v in enumerate(row):
                agg[1 + i] += v
    return {'version': 3, 'folders': folders, 'titles': out,
            'folded': [[fi, *agg] for fi, agg in sorted(folded.items())]}


def disk_space(local_path, media_path):
    """Free and total bytes of the filesystem under each root, for the map's header.

    `same` says the two roots report one filesystem, so the card shows one free
    figure. Counts only — the details reach the debug report. A root that isn't
    there or can't be asked is left out rather than read as empty (R1).
    """
    out, devs = {}, {}
    for name, path in (('torrents', local_path), ('media', media_path)):
        if not path:
            continue
        try:
            st = os.stat(path)
            du = shutil.disk_usage(path)
        except OSError:
            continue
        out[name] = {'free': du.free, 'total': du.total}
        devs[name] = st.st_dev
    if not out:
        return None
    out['same'] = len(devs) == 2 and devs['torrents'] == devs['media']
    return out


# ---------------------------------------------------------------------------
# Exclusion suggestions (2026-11-20)
# ---------------------------------------------------------------------------
#
# A new install has the always-on rules and nothing else, and what's left for a
# user to exclude is their own: a torrent category nothing reaches the library
# from (games, software, books), a library folder no arr manages (home videos),
# full-disc rips. No fixed list can name the first two, so the scan does, from
# evidence it already has, and Settings shows each with its figures and the
# rule it would add. Nothing is written until the user adds one and saves.
#
# Three kinds, each refused where the evidence could mean something else:
#
# * **A torrent folder** (top level, `literal:` + its full container path): at
#   least two finished registrations under it, none with a file in the library
#   or a copy there, while some registration elsewhere has one. Nothing linked
#   anywhere is a wrong path in Settings, not a category to hide; a download
#   still running is no evidence (T4); one torrent alone could be an import
#   that hasn't happened yet.
# * **A library folder** (top level): every byte Unmanaged, while another folder
#   holds something an arr manages or a link. Unmanaged exists only where every
#   arr answered in full (R1), so a scan they didn't answer suggests none.
# * **A disc-rip preset**: a BDMV or VIDEO_TS folder found with its preset off.
#
# **The rule is the folder's full container path**: the usual layout names both
# trees' folders alike (torrents/music, media/music), and a relative rule
# matches both. `literal:` is what the Exclude buttons write (R4), so a bracket
# in a folder's name can't make it a pattern. It holds names, so it's its own
# file_results row, never in the details or the debug report. What the user
# dismissed and what's already in the config are filtered when it's read
# (`app.exclusion_suggestions`), not here, so a dismissal applies at once.
EXCLUSION_SUGGESTIONS_MAX = 10      # of each kind, largest first


def _map_folder_sums(row):
    """`{(root, top-level folder): [files, b0 … b7]}` from a `library_map_row`
    row, its folded titles included."""
    sums = {}
    folders = row.get('folders') or []
    for entries in (row.get('titles') or (), row.get('folded') or ()):
        for e in entries:
            key = tuple(folders[e[0]])
            s = sums.get(key)
            if s is None:
                s = sums[key] = [0] * (1 + MAP_STATES)
            s[0] += e[2]
            for i in range(MAP_STATES):
                s[1 + i] += e[3 + i]
    return sums


def _folder_rule(root, folder):
    return 'literal:' + root.rstrip('/\\') + '/' + folder + '/'


def exclusion_suggestions(cfg, torrent_folders, map_row, discs):
    """The scan's exclusion suggestions, largest first within each kind.

    `torrent_folders` is `_mark_whole_torrents`' tally, `map_row` this scan's
    `library_map_row` and `discs` what that filled in. Each suggestion has an
    `id` (`torrents:<folder>`, `library:<folder>`, `preset:<name>`) that a
    dismissal is stored under, its `kind`, and its figures; a folder's carries
    the `rule` it would add, a preset's the `preset` it would turn on.
    """
    sums = _map_folder_sums(map_row or {})
    out = []

    local = cfg.get('LOCAL_PATH') or ''
    media = cfg.get('MEDIA_PATH') or ''
    tf = torrent_folders or {}
    if local and any(t['imported'] for t in tf.values()):
        media_key = _norm_abs(media) if media else None
        found = []
        for top, t in tf.items():
            if not top or t['imported'] or t['finished'] < 2:
                continue
            if media_key and any(_path_under(_norm_abs(p), media_key)
                                 for dups in t['copies'] for p in dups):
                continue
            s = sums.get(('torrents', top))
            size = sum(s[1:]) if s else 0
            rule = _folder_rule(local, top)
            if not size or len(rule) > EXCLUSION_PATTERN_MAX_CHARS:
                continue
            cats = sorted(t['categories'])
            found.append({'id': 'torrents:' + top, 'kind': 'torrents', 'folder': top, 'rule': rule,
                          'category': cats[0] if len(cats) == 1 else None,
                          'torrents': t['torrents'], 'files': s[0], 'size': size,
                          'orphaned_size': s[1 + MAP_ORPHANED]})
        found.sort(key=lambda x: -x['size'])
        out.extend(found[:EXCLUSION_SUGGESTIONS_MAX])

    if media:
        lib = {folder: s for (root, folder), s in sums.items() if root == 'library'}
        unmanaged = 1 + MAP_UNMANAGED
        found = []
        for folder, s in lib.items():
            if not folder or not s[unmanaged] or sum(s[1:]) != s[unmanaged]:
                continue
            # Another folder holds something an arr manages, or a link: the
            # arrs' answer covers this library, and this folder is outside it.
            if not any(sum(o[1:]) > o[unmanaged] for f2, o in lib.items() if f2 != folder):
                continue
            rule = _folder_rule(media, folder)
            if len(rule) > EXCLUSION_PATTERN_MAX_CHARS:
                continue
            found.append({'id': 'library:' + folder, 'kind': 'library', 'folder': folder, 'rule': rule,
                          'files': s[0], 'size': s[unmanaged]})
        found.sort(key=lambda x: -x['size'])
        out.extend(found[:EXCLUSION_SUGGESTIONS_MAX])

    on = set(cfg.get('DISC_RIP_EXCLUSION_PRESETS') or [])
    for kind in ('bluray', 'dvd'):
        d = (discs or {}).get(kind)
        if d and kind not in on and (d['library'] or d['torrents']):
            out.append({'id': 'preset:' + kind, 'kind': 'preset', 'preset': kind,
                        'discs': {'library': d['library'], 'torrents': d['torrents']}})
    return out


def pending_exclusion_suggestions(suggestions, cfg):
    """The stored suggestions less what the config already answers: one the
    user dismissed, a rule already in the list, a preset already on. Read at
    request time, so a save takes a suggestion off before the next scan."""
    dismissed = set(s for s in (cfg.get('EXCLUSION_SUGGESTIONS_DISMISSED') or []) if isinstance(s, str))
    rules = set(p.strip() for p in (cfg.get('EXCLUSION_PATTERNS') or []) if isinstance(p, str))
    presets = set(cfg.get('DISC_RIP_EXCLUSION_PRESETS') or [])
    out = []
    for s in suggestions or []:
        if not isinstance(s, dict) or s.get('id') in dismissed:
            continue
        if s.get('rule') in rules or s.get('preset') in presets:
            continue
        out.append(s)
    return out


def process_health_metrics(media_files, torrent_files, cfg, update_history=True,
                           extra_details=None, history_sink=None):
    """The dashboard for one scan.

    `history_sink`, when given, receives the updated history instead of it being
    written here. The audit passes one so the history point lands **inside** the
    publish transaction (S04): the hourly/daily series is accumulated, so a point
    written for a scan whose inventory never published is the same kind of
    fiction CLEANUP §10 refuses for a refused scan.
    """
    history = db_load_history()
    now     = datetime.now()
    or_ratio  = float(cfg.get('OR_RATIO',  0.01))
    ni_ratio  = float(cfg.get('NI_RATIO',  0.01))
    dup_ratio = float(cfg.get('DUP_RATIO', 0.01))
    # Exclude files marked as excluded from all scoring
    scoring_media    = [f for f in media_files    if not f.get('excluded')]
    scoring_torrents = [f for f in torrent_files  if not f.get('excluded')]
    total_media_size      = sum(f['size'] for f in scoring_media)
    hardlinked_media_size = sum(f['size'] for f in scoring_media if f.get('linked_paths'))
    total_torrents_size   = sum(f['size'] for f in scoring_torrents)
    # The bytes both trees hold, counted once: the library map's "saved by
    # hardlinks", and what turns the two totals into bytes on disk.
    # `hardlinked_media_size` can't stand in for it: a library file whose torrent
    # twin is excluded counts there but not in the torrent total (one linked
    # disc rip can make it larger than the whole torrent folder). The smaller
    # of the two sides is what is held twice.
    shared_size = min(sum(f['size'] for f in scoring_torrents if f.get('linked_paths')),
                      hardlinked_media_size)
    orphaned_torrent_size = sum(f['size'] for f in scoring_torrents if f['status'] == 'Orphaned')
    # A sidecar of a torrent the library holds is not "not imported" (T19). An
    # unfinished download still is, here: T4 left the per-file figure alone.
    not_imported = [f for f in scoring_torrents
                    if not f['imported'] and f['status'] != 'Orphaned' and not f.get('sidecar')]
    not_imported_size = sum(f['size'] for f in not_imported)
    seen_files = set()
    dup_size = dup_count = 0
    for f in scoring_media + scoring_torrents:
        file_id = f.get('file_id', f.get('inode'))
        if f.get('duplicate_paths') and file_id not in seen_files:
            seen_files.add(file_id); dup_size += f['size']; dup_count += 1
    # How many of the 100 points each category is worth. Configurable so a user
    # whose workflow legitimately lacks a category (e.g. torrents removed once
    # seeding requirements are met, leaving healthy but unhardlinked media) can
    # stop being marked down for it. Defaults reproduce the original 70/10/10/10.
    pts     = score_weight_points(cfg)
    hl_max  = pts['WEIGHT_HARDLINKED']
    or_max  = pts['WEIGHT_ORPHANED']
    ni_max  = pts['WEIGHT_NOT_IMPORTED']
    dup_max = pts['WEIGHT_DUPLICATES']
    hl_ratio = (hardlinked_media_size / total_media_size) if total_media_size > 0 else 1.0
    hl_score = hl_ratio * hl_max
    or_limit   = total_torrents_size * or_ratio
    or_penalty = (orphaned_torrent_size / or_limit) * or_max if or_limit > 0 else (or_max if orphaned_torrent_size > 0 else 0)
    or_score   = max(0, or_max - or_penalty)
    ni_limit   = total_torrents_size * ni_ratio
    ni_penalty = (not_imported_size / ni_limit) * ni_max if ni_limit > 0 else (ni_max if not_imported_size > 0 else 0)
    ni_score   = max(0, ni_max - ni_penalty)
    dup_limit   = total_torrents_size * dup_ratio
    dup_penalty = (dup_size / dup_limit) * dup_max if dup_limit > 0 else (dup_max if dup_size > 0 else 0)
    dup_score   = max(0, dup_max - dup_penalty)
    final_score = round(max(0, min(100, hl_score + or_score + ni_score + dup_score)), 1)
    # Read off the unfiltered list: dead cross-seed registrations hang off
    # orphaned and imported records too, which the scoring subset still carries.
    triage_counts = count_triage_items(torrent_files)
    if   final_score >= 90: status_text = "Great"
    elif final_score >= 75: status_text = "Good"
    elif final_score >= 50: status_text = "Fair"
    else:                   status_text = "Poor"
    current_stat = {
        "timestamp": now.isoformat(), "health_score": final_score,
        "details": {
            "total_media_size": total_media_size, "hardlinked_media_size": hardlinked_media_size,
            "total_torrents_size": total_torrents_size, "orphaned_torrent_size": orphaned_torrent_size,
            "shared_size": shared_size,
            "not_imported_size": not_imported_size, "duplicate_size": dup_size,
            "orphaned_torrent_count": sum(1 for f in scoring_torrents if f['status'] == 'Orphaned'),
            # Cleanup's Excluded box. Counted here rather than carried on the
            # compact `cleanup` row, which holds only what the page acts on —
            # see app._cleanup_records. Per record, i.e. per inode.
            "orphaned_excluded_count": sum(1 for f in torrent_files
                                           if f['status'] == 'Orphaned' and f.get('excluded')),
            # Cleanup's leftover-link rows (C17), one per live inode: the rest of
            # the page's count, beside `orphaned_torrent_count`, for the sidebar
            # badge. Zero bytes, so the score and Rounds never see them.
            "leftover_count": sum(1 for f in torrent_files if f.get('leftover')),
            "not_imported_count": len(not_imported),
            "dead_seed_count": sum(1 for f in scoring_torrents
                                   if f['imported'] and f['status'] != 'Orphaned'
                                   and f.get('tracker_health') == 'unregistered'),
            # Per-torrent Triage row counts (the counts above are per file).
            # The sidebar badge and the Next steps Triage card read this so
            # they agree with the page — see audit.count_triage_items.
            "triage_counts": triage_counts,
            # Scored file counts — cheap here, and the only place the totals are
            # known without re-deserializing the full file lists.
            "media_file_count": len(scoring_media), "torrent_file_count": len(scoring_torrents),
            "duplicate_count": dup_count, "or_limit": or_limit, "ni_limit": ni_limit,
            "dup_limit": dup_limit, "hl_score": round(hl_score,1), "or_score": round(or_score,1),
            "ni_score": round(ni_score,1), "dup_score": round(dup_score,1),
            # Points each category was worth for this run. The dashboard reads
            # these as the card denominators — without them it would show the
            # old hardcoded 70/10/10/10 next to weighted scores.
            "hl_max": round(hl_max,1), "or_max": round(or_max,1),
            "ni_max": round(ni_max,1), "dup_max": round(dup_max,1),
            # Library shape, for the Next steps prize layer. Scalars, folded into
            # a pass over scoring_media that already runs.
            **_library_shape(scoring_media),
            # Seeding time (from the source layer) and oldest media file (from
            # the walk). Passed in rather than computed here — neither is
            # derivable from the assembled file records.
            **(extra_details or {}),
        }
    }
    if update_history:
        history['hourly_stats'].append(current_stat)
        cutoff   = now - timedelta(hours=48)
        to_daily = [s for s in history['hourly_stats'] if datetime.fromisoformat(s['timestamp']) < cutoff]
        history['hourly_stats'] = [s for s in history['hourly_stats'] if datetime.fromisoformat(s['timestamp']) >= cutoff]
        daily_groups = {}
        for s in to_daily:
            daily_groups.setdefault(s['timestamp'][:10], []).append(s['health_score'])
        for day, scores in daily_groups.items():
            if not any(d['date'] == day for d in history['daily_stats']):
                history['daily_stats'].append({"date": day, "avg_score": round(sum(scores)/len(scores),1),
                                               "min_score": min(scores), "max_score": max(scores)})
        history['daily_stats'] = history['daily_stats'][-90:]
        (history_sink or db_save_history)(history)
    combined_chart = list(history['daily_stats'])
    recent_groups  = {}
    for s in history['hourly_stats']:
        day_str = s['timestamp'][:10]
        if not any(d['date'] == day_str for d in history['daily_stats']):
            recent_groups.setdefault(day_str, []).append(s['health_score'])
    for day in sorted(recent_groups):
        scores = recent_groups[day]
        combined_chart.append({"date": day, "avg_score": round(sum(scores)/len(scores),1),
                                "min_score": min(scores), "max_score": max(scores)})
    trend = None
    if len(combined_chart) >= 2:
        trend = round(combined_chart[-1]['avg_score'] - combined_chart[-2]['avg_score'], 1)
    return {"score": final_score, "status": status_text, "trend": trend,
            "current": current_stat, "history_chart": combined_chart}


# ---------------------------------------------------------------------------
# Upload / yield stats
# ---------------------------------------------------------------------------

def _canon_upload_snapshot(snap, aliases):
    """A stored upload snapshot, keyed the way the latest scan names trackers.

    Two folds, both for history written before them. A host stored with its
    port (`tracker.example:2710`) is the host without it; were both in one snapshot
    they'd be different torrents, so their sums add. And an alias
    (`sources.TrackerTally`) folds into its tracker: the same torrents under a
    second host, so the same sums, and the larger is kept rather than the two
    added, because an old snapshot's two hosts may have differed by a torrent.
    A snapshot written since needs neither, and comes back as it was.
    """
    out = {}
    for host, data in snap.items():
        if host.startswith('_') or not isinstance(data, dict):
            out[host] = data
            continue
        h = strip_port(host)
        prev = out.get(h)
        if prev is None:
            out[h] = data
            continue
        merged = dict(prev)
        for k, v in data.items():
            if isinstance(v, (int, float)) and isinstance(merged.get(k, 0), (int, float)):
                merged[k] = merged.get(k, 0) + v
        out[h] = merged
    for member, keep in (aliases or {}).items():
        m = out.pop(member, None)
        if not isinstance(m, dict):
            continue
        k = out.get(keep)
        if not isinstance(k, dict):
            out[keep] = m
            continue
        merged = dict(k)
        for f, v in m.items():
            if isinstance(v, (int, float)) and isinstance(merged.get(f, 0), (int, float)):
                merged[f] = max(merged.get(f, 0), v)
        out[keep] = merged
    return out


def _stored_tracker_aliases(conn=None):
    """The latest scan's aliases, which every stored snapshot is read through."""
    try:
        return db_get_meta('tracker_aliases', None, conn=conn) or {}
    except Exception as e:
        log.debug(f"tracker aliases unreadable, reading snapshots as stored: {e}")
        return {}


def _daily_upload_deltas(rows):
    """{date: {host: bytes uploaded}} from consecutive snapshots.

    `rows` are canonical (`_canon_upload_snapshot`) and free of
    `_trackers_unanswered` scans.
    """
    daily_by_tracker = {}
    for i in range(1, len(rows)):
        prev_row = rows[i - 1]
        curr_row = rows[i]
        prev_snap = prev_row['snapshot']
        curr_snap = curr_row['snapshot']

        # Skip if the number of contributing instances changed — a step-change
        # in instance count means the cumulative totals shifted baseline (new
        # instance history added, or a partial snapshot when one was unreachable).
        # Treat missing _instance_count (old snapshots) as 1 for backward compat.
        if (prev_snap.get('_instance_count') or 1) != (curr_snap.get('_instance_count') or 1):
            continue

        try:
            datetime.fromisoformat(prev_row['taken_at'])
            t_curr = datetime.fromisoformat(curr_row['taken_at'])
        except ValueError:
            continue
        date_str = t_curr.strftime('%Y-%m-%d')
        bucket = daily_by_tracker.setdefault(date_str, {})

        for host, curr_data in curr_snap.items():
            if host == 'Unknown' or host.startswith('_'):
                continue
            prev_data = prev_snap.get(host)
            if prev_data is None:
                continue
            delta = curr_data['uploaded'] - prev_data['uploaded']
            # Counter reset (qBit restart) — skip rather than go negative
            if delta < 0:
                continue
            bucket[host] = bucket.get(host, 0) + delta
    return daily_by_tracker


def compute_previous_upload(days=30, from_date=None, to_date=None, conn=None):
    """The window of the same length just before the one asked for: what it
    uploaded, in total and per tracker, for the Trackers page's "on the 30 days
    before".

    None for All, and None when the stored history doesn't reach back across the
    whole earlier window: a comparison with part of a window would read as a drop.
    """
    now = datetime.now()
    try:
        if from_date:
            start = datetime.fromisoformat(from_date)
            if not to_date:
                end = now
            elif len(to_date) <= 10:
                end = datetime.fromisoformat(to_date) + timedelta(days=1)
            else:
                end = datetime.fromisoformat(to_date)
        elif days:
            end, start = now, now - timedelta(days=days)
        else:
            return None
    except ValueError:
        return None
    span = end - start
    if span.total_seconds() <= 0:
        return None
    prev_start = start - span
    rows = db_get_upload_snapshots(from_date=prev_start.isoformat(), to_date=start.isoformat(),
                                   conn=conn)
    aliases = _stored_tracker_aliases(conn)
    rows = [dict(r, snapshot=_canon_upload_snapshot(r['snapshot'], aliases)) for r in rows]
    rows = [r for r in rows if not r['snapshot'].get('_trackers_unanswered')]
    if len(rows) < 2:
        return None
    try:
        if datetime.fromisoformat(rows[0]['taken_at']) - prev_start > timedelta(days=1):
            return None
    except ValueError:
        return None
    by_tracker = {}
    for day in _daily_upload_deltas(rows).values():
        for host, delta in day.items():
            by_tracker[host] = by_tracker.get(host, 0) + delta
    return {
        "from":       prev_start.strftime('%Y-%m-%d'),
        "to":         (start - timedelta(seconds=1)).strftime('%Y-%m-%d'),
        "days":       max(1, round(span.total_seconds() / 86400)),
        "total":      sum(by_tracker.values()),
        "by_tracker": by_tracker,
    }


def compute_upload_stats(days=30, from_date=None, to_date=None, conn=None):
    """Compute per-tracker upload deltas and yield from stored snapshots.

    Returns None if fewer than 2 snapshots exist (not enough data for deltas).
    Pass from_date/to_date (ISO date strings) to query a specific range instead of days.
    `conn` reads through an open transaction — the audit computes its yield
    summary inside the publish, after writing this scan's own snapshot, which is
    what keeps the stored figure identical to the pre-Phase-13 ordering.
    """
    all_rows = db_get_upload_snapshots(since_days=days, from_date=from_date, to_date=to_date,
                                       conn=conn)
    # Every snapshot keyed the way the latest scan names trackers, so a tracker
    # whose hosts were folded keeps one continuous series.
    aliases = _stored_tracker_aliases(conn)
    all_rows = [dict(r, snapshot=_canon_upload_snapshot(r['snapshot'], aliases)) for r in all_rows]
    # A scan that could not fetch some torrents' tracker lists filed their
    # upload under `Unknown`, so every tracker it touched dips for that scan
    # and returns on the next. A dip reads as a counter reset and is skipped,
    # and the return counts in full: one such scan put 3.9 TB on a 94 GB day.
    # Leaving the scan out of every per-tracker series diffs the scan before
    # it against the scan after it, so the interval's real upload still counts.
    # Its `_library` block doesn't depend on trackers, and is kept.
    rows = [r for r in all_rows if not r['snapshot'].get('_trackers_unanswered')]
    if len(rows) < 2:
        return None

    # Daily buckets: {date_str: {host: delta_bytes}}
    daily_by_tracker = _daily_upload_deltas(rows)

    # Build daily_uploads list in date order
    daily_uploads = [
        {
            "date":       date_str,
            "total":      sum(v for v in by_tracker.values()),
            "by_tracker": dict(by_tracker),
        }
        for date_str, by_tracker in sorted(daily_by_tracker.items())
    ]

    # Per-day point-in-time stats: seeding_size, orphaned_size, not_imported_size
    # Use the last snapshot of each day (all rows, not just delta pairs)
    daily_point_by_tracker = {}
    daily_library_by_date  = {}
    # New library files per day, by how they arrived. Each snapshot holds its own
    # scan's count, so a day is the **sum** of its scans, not its last one.
    daily_new_media        = {}
    for row in all_rows:
        try:
            t = datetime.fromisoformat(row['taken_at'])
        except ValueError:
            continue
        date_str = t.strftime('%Y-%m-%d')
        if not row['snapshot'].get('_trackers_unanswered'):
            day_stats = {}
            for host, snap_data in row['snapshot'].items():
                if host == 'Unknown' or host.startswith('_'):
                    continue
                day_stats[host] = {
                    'seeding_size':      snap_data.get('seeding_size', 0),
                    'orphaned_size':     snap_data.get('orphaned_size', 0),
                    'not_imported_size': snap_data.get('not_imported_size', 0),
                }
            daily_point_by_tracker[date_str] = day_stats
        # Library-wide block (hardlinked/duplicates) — absent in old snapshots
        lib = row['snapshot'].get('_library')
        if isinstance(lib, dict):
            nm = lib.get('new_media')
            if isinstance(nm, dict):
                # `moved` isn't new (2026-11-20): the card says it, apart from
                # the bars. Snapshots from before it was counted have none.
                day = daily_new_media.setdefault(date_str, {'linked': 0, 'copies': 0, 'unseeded': 0, 'moved': 0})
                for k in day:
                    day[k] += int(nm.get(k) or 0)
            daily_library_by_date[date_str] = {k: v for k, v in lib.items() if k != 'new_media'}

    daily_tracker_stats = [
        {'date': date_str, 'by_tracker': stats}
        for date_str, stats in sorted(daily_point_by_tracker.items())
    ]
    daily_library_stats = [
        {'date': date_str, **stats}
        for date_str, stats in sorted(daily_library_by_date.items())
    ]

    # Total uploaded over the period
    total_uploaded = sum(d['total'] for d in daily_uploads)

    # Use latest snapshot for seeding sizes
    latest_snap = rows[-1]['snapshot']

    # Earliest and latest timestamps for actual period coverage
    try:
        t_first = datetime.fromisoformat(rows[0]['taken_at'])
        t_last  = datetime.fromisoformat(rows[-1]['taken_at'])
        period_days = max(1, math.ceil((t_last - t_first).total_seconds() / 86400)) if t_last > t_first else 1
    except ValueError:
        period_days = days if days > 0 else 1

    # Per-tracker totals across the full period
    tracker_totals = {}
    for d in daily_uploads:
        for host, delta in d['by_tracker'].items():
            tracker_totals[host] = tracker_totals.get(host, 0) + delta

    # Build tracker_yields list
    tracker_yields = []
    total_seeding_size = 0
    for host, snap_data in latest_snap.items():
        if host == 'Unknown' or host.startswith('_'):
            continue
        seeding_size = snap_data.get('seeding_size', 0)
        total_seeding_size += seeding_size
        uploaded = tracker_totals.get(host, 0)
        yld = (uploaded / seeding_size) if seeding_size > 0 else None
        tracker_yields.append({
            "tracker":      host,
            "uploaded":     uploaded,
            "seeding_size": seeding_size,
            "yield":        round(yld, 4) if yld is not None else None,
        })
    tracker_yields.sort(key=lambda x: (x['yield'] is None, -(x['yield'] or 0)))

    library_yield = (total_uploaded / total_seeding_size) if total_seeding_size > 0 else None

    return {
        "period_days":         period_days,
        "library_yield":       round(library_yield, 4) if library_yield is not None else None,
        "total_uploaded":      total_uploaded,
        "total_seeding_size":  total_seeding_size,
        "daily_uploads":       daily_uploads,
        "daily_tracker_stats": daily_tracker_stats,
        "daily_library_stats": daily_library_stats,
        # Only days a scan counted: a day before counting began is absent, not 0.
        "daily_new_media":     [{'date': d, **v} for d, v in sorted(daily_new_media.items())],
        "tracker_yields":      tracker_yields,
    }


def _build_yield_summary(conn=None):
    """Lightweight yield summary for embedding in /api/results."""
    stats = compute_upload_stats(30, conn=conn)
    if stats is None:
        return None
    top = next((t for t in stats['tracker_yields'] if t['yield'] is not None), None)
    return {
        "library_yield_30d":  stats['library_yield'],
        "total_uploaded_30d": stats['total_uploaded'],
        "top_tracker": {"name": top['tracker'], "yield": top['yield']} if top else None,
    }


# ---------------------------------------------------------------------------
# Diff engine
# ---------------------------------------------------------------------------

# Signature bitmask bits — a compact per-file fingerprint of the only fields
# compute_diff cares about on the *previous* side. Stored as {path: int} so
# diffing against the last scan never deserializes the previous full record
# list (multi-GB of Python objects for 500K+ file libraries).
SIG_ORPHANED = 1
SIG_IMPORTED = 2
SIG_HAS_DUPS = 4
# Excluded files are walked and stored like any other, but never scored. The bit
# records the exclusion state *as of that scan*, which is what lets
# `count_pile_resolved` tell "deleted a file that was on the pile" from "deleted
# a sidecar that never counted" — and immunises it against exclusion churn.
SIG_EXCLUDED = 8
# On the Triage pile in its own right: not-imported, or an imported dead seed.
# Needed because "not imported" alone no longer describes the pile — a dead seed
# is imported and still sits in Triage, so without this bit `count_pile_resolved`
# could not see one leave. Carriers of dead cross-seed registrations deliberately
# do NOT set this: those are counted by hash (several can ride one record, and
# the record itself is a healthy file that never leaves).
SIG_ON_PILE = 16


def file_signatures(files):
    """Build the compact {path: bitmask} diff signature for a file list."""
    return {
        f['path']: (
            (SIG_ORPHANED if f.get('status') == 'Orphaned' else 0)
            | (SIG_IMPORTED if f.get('imported') else 0)
            | (SIG_HAS_DUPS if f.get('duplicate_paths') else 0)
            | (SIG_EXCLUDED if f.get('excluded') else 0)
            | (SIG_ON_PILE if _is_pile_item(f) else 0)
        )
        for f in files
    }


def new_media_class(f, torrent_root):
    """How a library file new since the last scan arrived (the dashboard's New in
    the library card): `linked` to a torrent file, a `copies` of one (identical
    bytes, its own inode, so the link wasn't made), or `unseeded` (neither: a
    rip, a Usenet grab, a copy of another library file). Says nothing about who
    made a copy — the first real copy Dedupe found was made by hand (DEDUPE).

    **Videos only** (`_map_video`, the map's rule), so `None` for anything else,
    linked or not (2026-11-20, the user's call: the card is about the library).
    Bazarr writes a subtitle beside every new episode, so a healthy library read
    as half its new files not seeded, and a hardlinked `.nfo` counted twice for
    one episode."""
    if not _map_video(f.get('path') or ''):
        return None
    if f.get('linked_paths'):
        return 'linked'
    for p in f.get('duplicate_paths') or ():
        if not torrent_root or _path_under(_norm_abs(p), torrent_root):
            return 'copies'
    return 'unseeded'


# A moved or renamed library file is not a new one (2026-11-20). The diff knows
# a library file by its path, so renaming a folder read as every file in it
# arriving unseeded. A file keeps its inode through a move, and the scan tells
# a move two ways, neither of them a pass of its own:
#
# - **A linked file by its torrent file.** The torrent tree's signatures already
#   say whether each torrent file was linked last scan (`SIG_IMPORTED`). A new
#   library path on a torrent file that was linked before is the same bytes
#   under a new name; only a newly linked torrent file (`newly_linked`, filled
#   by the torrent diff where it already finds `newly_imported`) is an arrival.
# - **An unlinked file by its key**, `hash((inode, size))`, which
#   `_assemble_records` keeps for every unlinked library record (`library_keys`
#   is the same rule over records) and the publish stores as `media_keys`. A new
#   unlinked path whose key the previous scan held is `moved`.
#
# The size keeps a reused inode from passing for a move: an upgrade by copy
# frees the old file's inode and can be given it straight back. The device
# isn't in it, because a remount can renumber it. A hash of a tuple of ints is
# the same in every process (only str and bytes are salted), and since 3.8 in
# every Python; if that ever changed, one scan would count its moves as new, as
# every scan did before.
_ARRIVALS = ('linked', 'copies', 'unseeded', 'moved')
_ARRIVAL_CODE = {name: i for i, name in enumerate(_ARRIVALS)}
_LINKED = _ARRIVAL_CODE['linked']
_MOVED = _ARRIVAL_CODE['moved']
_NO_KEY = -1           # what no tuple hashes to (CPython turns -1 into -2)
_MOVE_CHUNK = 65536    # new paths checked against the previous keys at a time


def _file_key(f):
    ino = f.get('inode')
    return hash((ino, f['size'])) if ino is not None else _NO_KEY


def library_keys(media_files):
    """`hash((inode, size))` of each library record no torrent file is linked
    to, as an `array('q')`, 8 bytes a file. The rule `_assemble_records` keeps
    `unlinked_keys` by, over the records it built (tests, and the parity test
    that holds the two equal); a record without an inode is left out."""
    return array('q', (hash((f['inode'], f['size'])) for f in media_files
                       if not f.get('linked_paths') and f.get('inode') is not None))


def _mark_moves(codes, keys, load_prev):
    """Re-mark as `moved` each counted new unlinked path whose key the previous
    scan's library held. A chunk of the new paths' keys at a time against one
    pass over the previous array, so a whole library renamed holds a chunk's
    set, never one the size of the library. Linked paths are `newly_linked`'s
    to decide."""
    prev = load_prev()
    if prev is None or not len(prev):
        return
    for start in range(0, len(keys), _MOVE_CHUNK):
        chunk = keys[start:start + _MOVE_CHUNK]
        hits = set(chunk)
        hits.discard(_NO_KEY)
        if not hits:
            continue
        hits.intersection_update(prev)
        if hits:
            for i, k in enumerate(chunk, start):
                if k in hits and codes[i] != _LINKED:
                    codes[i] = _MOVED


def _ordered_totals(totals):
    """`totals` in one order whatever order its changes were met in: lists as
    `_DIFF_LISTS`, the library before the torrent tree."""
    return {k: {t: totals[k][t] for t in ('media', 'torrents') if t in totals[k]}
            for k in _DIFF_LISTS if k in totals}


def compute_diff_from_signatures(prev_sigs_by_tab, curr_snap, prev_score=None,
                                 new_media=None, torrent_root=None, prev_library_keys=None,
                                 newly_linked=None):
    """Diff the current snapshot against compact signatures of the previous scan.

    prev_sigs_by_tab: {'media': {path: bitmask}, 'torrents': {path: bitmask}}
    Lists are capped at 50 entries during collection (not after) so a mass
    rename/move can't transiently allocate one diff entry per file. `totals`
    counts each list's changes by tree, uncapped, so Audit History can say how
    many a capped list left out.

    `new_media`, when a dict of counters (`linked`, `copies`, `unseeded`), is
    filled in place with every new library path's `new_media_class`, uncapped
    and whether or not anything else changed: an out-parameter like the walk's
    `walk_report`, so the return value every caller reads is unchanged. Counted
    here because this loop already visits every library file against the
    previous scan's paths. `torrent_root` is `_norm_abs`'d. Each library
    `new_files` entry the list keeps says how its file arrived (`arrived`), when
    it was counted.

    A moved or renamed file counts as `moved` (added to `new_media` only when
    there are any), not as an arrival, decided after both trees (the scan diffs
    them in two calls, the torrent tree's first):

    - `newly_linked`, a set, is filled by the torrent tree's diff with the key
      (`_file_key`) of each torrent file linked now and not last scan, and read
      for the library's: a new linked path whose key isn't in it was linked
      before. `None`, or a torrent tree diffed here with no previous scan of
      it (could not ask), counts every linked path as an arrival.
    - `prev_library_keys`, a callable returning the previous scan's unlinked
      keys (`library_keys`; `None`: could not ask), is called only when the
      library has a counted new unlinked path and a removed one, since a move
      leaves both.
    """
    if not prev_sigs_by_tab or not curr_snap:
        return None

    changes = {
        'newly_orphaned':      [],
        'newly_imported':      [],
        'new_duplicates':      [],
        'resolved_duplicates': [],
        'new_files':           [],
        'removed_files':       [],
        'score_delta':         None,
    }
    CAP = 50
    has_changes = False
    totals = {}

    cs = (curr_snap.get('dashboard') or {}).get('score')
    if prev_score is not None and cs is not None:
        changes['score_delta'] = round(cs - prev_score, 1)

    def add(key, entry):
        nonlocal has_changes
        has_changes = True
        by_tab = totals.setdefault(key, {})
        by_tab[entry['tab']] = by_tab.get(entry['tab'], 0) + 1
        if len(changes[key]) < CAP:
            changes[key].append(entry)
            return True
        return False

    # The library's counted new paths, resolved once the torrent tree has said
    # which links are new: how each arrived and its key, a byte and 8 bytes (a
    # whole library renamed is millions of them), the entries the capped list
    # kept by index, and how many library paths went.
    codes, keys, listed, lib_removed = bytearray(), array('q'), [], 0
    # A torrent tree diffed here with no previous scan of it can't say which
    # links are new, as the caller's `None` says when it diffs the trees apart.
    links_known = newly_linked is not None and not (
        'torrent_files' in curr_snap and not prev_sigs_by_tab.get('torrents'))

    for tab, key in [('media', 'media_files'), ('torrents', 'torrent_files')]:
        prev = prev_sigs_by_tab.get(tab) or {}
        curr_paths = set()
        # A tree with no previous signatures is a first scan of it, where every
        # path is "new" and none of them arrived.
        count_new = new_media is not None and tab == 'media' and bool(prev)
        links = newly_linked if tab == 'torrents' else None

        for f in curr_snap.get(key, []):
            path = f['path']
            curr_paths.add(path)
            if path not in prev:
                entry = {'path': path, 'size': f['size'], 'tab': tab}
                kept = add('new_files', entry)
                if count_new and not f.get('excluded'):
                    how = new_media_class(f, torrent_root)
                    if how:
                        if kept:
                            listed.append((len(codes), entry))
                        codes.append(_ARRIVAL_CODE[how])
                        keys.append(_file_key(f))
                elif links is not None and f.get('imported'):
                    links.add(_file_key(f))
            else:
                sig = prev[path]
                if not (sig & SIG_ORPHANED) and f.get('status') == 'Orphaned':
                    add('newly_orphaned', {'path': path, 'size': f['size'], 'tab': tab})
                if tab == 'torrents' and not (sig & SIG_IMPORTED) and f.get('imported'):
                    add('newly_imported', {'path': path, 'size': f['size'], 'tab': tab})
                    if links is not None:
                        links.add(_file_key(f))
                if not (sig & SIG_HAS_DUPS) and f.get('duplicate_paths'):
                    add('new_duplicates', {'path': path, 'size': f['size'], 'tab': tab})
                if (sig & SIG_HAS_DUPS) and not f.get('duplicate_paths'):
                    add('resolved_duplicates', {'path': path, 'size': f['size'], 'tab': tab})

        removed = 0
        for path in prev:
            if path not in curr_paths:
                removed += 1
                add('removed_files', {'path': path, 'tab': tab})
        if tab == 'media':
            lib_removed = removed

    if codes:
        if links_known:
            for i, code in enumerate(codes):
                if code == _LINKED and keys[i] != _NO_KEY and keys[i] not in newly_linked:
                    codes[i] = _MOVED
        if (lib_removed and prev_library_keys is not None
                and (codes.count(_ARRIVAL_CODE['unseeded']) or codes.count(_ARRIVAL_CODE['copies']))):
            _mark_moves(codes, keys, prev_library_keys)
        for code, name in enumerate(_ARRIVALS):
            n = codes.count(code)
            if n:
                new_media[name] = new_media.get(name, 0) + n
        for i, entry in listed:
            entry['arrived'] = _ARRIVALS[codes[i]]

    if not has_changes:
        return None
    changes['totals'] = _ordered_totals(totals)
    return changes


_DIFF_LISTS = ('newly_orphaned', 'newly_imported', 'new_duplicates', 'resolved_duplicates',
               'new_files', 'removed_files')


def _merge_tab_diffs(media, torrents, prev_score, dashboard):
    """One change-log entry from the two trees' diffs, as one call over both
    gives it: each list the library's entries then the torrent tree's, 50 in
    all, the two trees' `totals` together, and nothing when neither tree
    changed."""
    if media is None and torrents is None:
        return None
    out = {k: ((media or {}).get(k) or []) + ((torrents or {}).get(k) or []) for k in _DIFF_LISTS}
    out = {k: v[:50] for k, v in out.items()}
    cs = (dashboard or {}).get('score')
    out['score_delta'] = round(cs - prev_score, 1) if prev_score is not None and cs is not None else None
    totals = {}
    for d in (media, torrents):
        for k, by_tab in ((d or {}).get('totals') or {}).items():
            for t, n in by_tab.items():
                totals.setdefault(k, {})[t] = totals.get(k, {}).get(t, 0) + n
    out['totals'] = _ordered_totals(totals)
    return {k: out[k] for k in _DIFF_LISTS + ('score_delta', 'totals')}


def compute_diff(prev_snap, curr_snap):
    """Diff two full snapshots. Thin wrapper over the signature-based diff,
    kept for callers/tests that hold both snapshots in memory."""
    if not prev_snap or not curr_snap:
        return None
    prev_sigs = {
        'media':    file_signatures(prev_snap.get('media_files', [])),
        'torrents': file_signatures(prev_snap.get('torrent_files', [])),
    }
    prev_score = (prev_snap.get('dashboard') or {}).get('score')
    return compute_diff_from_signatures(prev_sigs, curr_snap, prev_score=prev_score)


def count_pile_resolved(prev_torrent_sigs, torrent_files, prev_dead_regs=None, dead_regs=None):
    """Count items that genuinely left the Triage pile since the last scan.

    This is the Next steps shovel counter (`ns_progress['shoveled']`), and it
    counts *transitions*, not a drop in `not_imported_count`. The count-delta it
    replaces was gated on an exclusion fingerprint — any change to the exclusion
    set voided the whole interval, so a Triage session that deleted five real
    files and clicked one suggestion chip credited nothing. Triage renders those
    chips next to the delete button, so the reward layer was reliably punishing
    the workflow the page encourages.

    Counting transitions needs no such guard. Excluding a file does not remove
    it from the walk, so it produces no transition at all and simply cannot be
    mistaken for work; nothing here has to be defended against exclusion churn.

    The pile is everything Triage lists, not just the not-imported files: a
    dead seed removed via the client and a dead cross-seed registration retired
    are both a successful triage, and shovel credit is cheap. Anything that
    leaves the pile counts.

    Two units, because the pile has two:
      - **file records** — not-imported files and imported dead seeds, tracked
        by path through `SIG_ON_PILE` on the previous scan's signature map.
      - **dead registrations** — tracked by hash (`prev_dead_regs`), because
        several ride a single healthy carrier record that never leaves the walk,
        so a path-based diff cannot see one of three go.

    Still NOT credited, because neither is a *successful* triage:
      - going orphaned — the torrent left but the file stayed. The item moved to
        Cleanup rather than being resolved, and it pays out there, on the orphan
        zombie ladder.
      - getting excluded — hidden, not dug. Triage renders its exclusion
        suggestion chips right beside the delete button, so this is the normal
        case, and paying for it would turn "add a pattern" into a points button.
      - becoming a sidecar (T19) — the file didn't change; what counts as the
        pile did. The first scan to stamp them takes every `.nfo` of every
        imported torrent off the pile at once, which without this paid a point
        each. A torrent that imports later pays for its video, as it always did.

    Counting transitions needs no exclusion guard beyond that: excluding a file
    leaves it in the walk, so it produces no phantom transition. This is why the
    count-delta version — gated on an exclusion fingerprint, which voided the
    *entire* interval whenever the exclusion set moved — is gone.

    Caps do not apply: the change log's lists stop at 50 entries, so a real
    clearout must be counted here, off the signature map, not off the diff.
    """
    resolved = 0

    # ── Dead registrations, by hash ──────────────────────────────────────────
    if prev_dead_regs:
        if dead_regs is None:
            dead_regs = dead_registration_hashes(torrent_files)
        resolved += len(set(prev_dead_regs) - dead_regs)

    # ── File records, by path ────────────────────────────────────────────────
    if not prev_torrent_sigs:
        return resolved
    # `SIG_ON_PILE or not SIG_IMPORTED` reads both new and legacy signature rows:
    # scans written before the bit existed still identify their not-imported
    # files correctly, so an upgrade costs at most the dead seeds of one interval
    # rather than voiding it.
    on_pile = {
        path for path, sig in prev_torrent_sigs.items()
        if not (sig & (SIG_ORPHANED | SIG_EXCLUDED))
        and (sig & SIG_ON_PILE or not sig & SIG_IMPORTED)
    }
    if not on_pile:
        return resolved
    # A record is named after its inode's first *claimed* path (C17). A scan from
    # before that could name it after a leftover link the walk reached first, so
    # on the first scan after it, that record's path moves. The old spelling is
    # now one of its leftover paths, and is the same file still on the pile, not
    # one dug: without this the move paid one shovel point per moved record.
    pile_posix = None
    still = 0
    for f in torrent_files:
        listed = f['path'] in on_pile
        leftover = f.get('leftover')
        if not listed and not leftover:
            continue
        # Either still sitting on the pile, or it left by a route that isn't a
        # success (see the carve-outs above).
        if not (_is_pile_item(f) or f.get('status') == 'Orphaned' or f.get('excluded')
                or f.get('sidecar')):
            continue
        if listed:
            still += 1
        if leftover:
            if pile_posix is None:
                pile_posix = {str(p).replace('\\', '/') for p in on_pile}
            for p in [leftover.get('path')] + list(leftover.get('other_paths') or []):
                if p in pile_posix:
                    still += 1
    return resolved + len(on_pile) - still


# ---------------------------------------------------------------------------
# Pre-computed summary stats (avoid shipping raw file lists on /api/results)
# ---------------------------------------------------------------------------

# Pairs of trackers the Cross-seed effectiveness card lists. A library of N
# trackers has N(N-1)/2 pairs; past the top few they are noise.
_CROSS_SEED_PAIRS_KEPT = 6


def _compute_cross_seed_stats(media_files, aliases=None):
    """Library files by how many trackers seed them, and what each tracker seeds.

    Per tracker: `size`/`count` (library it seeds), and `only_size`/`only_count`,
    the part **no other tracker seeds** — what would lose its last seed if that
    tracker went. On a hardlinked library that is the tracker's own contribution,
    not disk it costs: the files are library either way. `pairs` are the tracker
    pairs that seed the most of the same library.

    `aliases` (`TrackerTally`) folds announce hosts that are one tracker, so a
    file on a two-host tracker is seeded once, not "cross-seeded" on itself.
    """
    if not media_files:
        return None
    buckets      = {}
    weighted_sum = 0
    total_size   = 0
    tracker_map  = {}
    pairs        = {}
    # Every number here is a function of a file's tracker set and its size, and
    # a library has a few hundred distinct sets, so the per-file pass only sums
    # by the record's own tuple and the sets are read once each afterwards. The
    # pass it replaced looped each file's trackers; this one is faster than it
    # with the pairs and the folding added (2026-11-13, Linux, 500K files).
    combos = {}
    for f in media_files:
        key = tuple(f.get('trackers') or ())
        c = combos.get(key)
        if c is None:
            combos[key] = [f['size'], 1]
        else:
            c[0] += f['size']
            c[1] += 1
    for raw, (size, files) in combos.items():
        real_trackers = canonical_trackers(raw, aliases)
        n = len(real_trackers)
        buckets[n]    = buckets.get(n, 0) + size
        weighted_sum += size * n
        total_size   += size
        for t in real_trackers:
            m = tracker_map.get(t)
            if m is None:
                m = tracker_map[t] = {'name': t, 'size': 0, 'count': 0, 'only_size': 0, 'only_count': 0}
            m['size']  += size
            m['count'] += files
            if n == 1:
                m['only_size']  += size
                m['only_count'] += files
        if n > 1:
            ordered = sorted(real_trackers)
            for i in range(n - 1):
                for j in range(i + 1, n):
                    key = (ordered[i], ordered[j])
                    pairs[key] = pairs.get(key, 0) + size
    multiplier   = weighted_sum / total_size if total_size > 0 else 0
    max_count    = max(buckets.keys()) if buckets else 0
    segments     = [{'count': i, 'size': buckets.get(i, 0)} for i in range(max_count + 1)]
    tracker_stats = sorted(tracker_map.values(), key=lambda x: -x['size'])
    top_pairs = sorted(pairs.items(), key=lambda kv: -kv[1])[:_CROSS_SEED_PAIRS_KEPT]
    return {
        'multiplier':    multiplier,
        'segments':      segments,
        'total_size':    total_size,
        'tracker_stats': tracker_stats,
        'pairs':         [{'trackers': list(k), 'size': v} for k, v in top_pairs],
    }


_TRACKER_FILE_FIELDS = ('seeding_count', 'seeding_size', 'orphaned_count', 'orphaned_size',
                        'not_imported_count', 'not_imported_size')


def _compute_tracker_file_stats(torrent_files, aliases=None):
    """Per tracker: seeding, orphaned and not-imported files and bytes.

    Summed by each record's tracker tuple, then spread to the trackers once per
    distinct tuple (see `_compute_cross_seed_stats`), with `aliases` folded there.

    **Seeding is every file a seeding torrent holds on disk, excluded or not**
    (2026-11-23). An exclusion says a file is no workflow's business, not that
    nobody seeds it, and since the disc-rip suggestions it can take a whole
    category of full-disc torrents out of a tracker's figure. Orphaned and not
    imported are the workflows' counts and still leave excluded files out.
    """
    combos = {}
    for f in torrent_files:
        status = f['status']
        excluded = f.get('excluded')
        if excluded and status != 'Seeding':
            continue
        key = tuple(f.get('trackers') or ())
        s = combos.get(key)
        if s is None:
            s = combos[key] = [0, 0, 0, 0, 0, 0]
        if status == 'Seeding':
            s[0] += 1
            s[1] += f['size']
            if excluded:
                continue
        elif status == 'Orphaned':
            s[2] += 1
            s[3] += f['size']
            continue
        if not f.get('imported') and not f.get('sidecar'):
            s[4] += 1
            s[5] += f['size']
    stats = {}
    for raw, s in combos.items():
        for t in canonical_trackers(raw, aliases):
            st = stats.get(t)
            if st is None:
                st = stats[t] = dict.fromkeys(_TRACKER_FILE_FIELDS, 0)
            for k, v in zip(_TRACKER_FILE_FIELDS, s):
                st[k] += v
    return stats


def _is_not_imported_torrent(f):
    """A torrent file that ought to be in the library and is not (TRIAGE T4).

    An **unfinished download is not one of these**, and used to be. A torrent at
    0% is not-imported by definition — the arr cannot import what does not exist
    yet — so a brand-new grab was the newest thing in the client and also a
    Triage row at its full final size, verdict `not_in_library`, with a delete
    button under copy reading "junk can be deleted". `status` could not rescue
    it either: a **paused** incomplete reads 'Paused', exactly like a paused
    complete one, which is why this tests the completion flag and not the state
    string.

    `completion_unknown` is deliberately *not* excluded here. Where the client
    exposed no usable completion field the row stays visible carrying its
    status, because auditorr never hides anything silently (T3/T15's rule) — the
    honest failure is a row you can see and judge, not a row that vanished.

    **Nor is a sidecar** (T19, `_mark_sidecars`): the `.nfo` or sample of a
    torrent whose video the library holds. No arr imports one, so it can never
    leave the pile, and it made nearly every scene release a Triage row.
    """
    return (
        not f.get('excluded')
        and not f.get('imported')
        and f.get('status') != 'Orphaned'
        and not f.get('incomplete')
        and not f.get('sidecar')
    )


def _is_triage_relevant(f):
    """Torrent-file records the Triage workflow reads: not-imported files,
    imported dead seeds, and carriers of dead cross-seed registrations.

    Persisted as the compact 'triage' file_results row at save time so the
    Triage page never deserializes the full torrent list (a few hundred MB of
    object graph on large libraries) for the ~2% of records it acts on.
    Must stay in lockstep with the filters in app.workflows_triage — the rule
    exists in three places (here, `_is_not_imported_torrent` above and
    `count_triage_items` below) and when they disagree the page, the stored
    subset and the sidebar badge each report a different number.
    """
    if f.get('excluded'):
        return False
    if f.get('dead_siblings'):
        return True
    if f.get('status') == 'Orphaned':
        return False
    if not f.get('imported'):
        return not f.get('incomplete') and not f.get('sidecar')
    return f.get('tracker_health') == 'unregistered'


def _is_cleanup_relevant(f):
    """Torrent-file records the Cleanup workflow reads: non-excluded orphans.

    Persisted as the compact 'cleanup' file_results row, the way 'triage' is, so
    neither the Cleanup page nor its delete script deserializes the full torrent
    list for the ~1% of records it acts on (CLEANUP C10). **Must stay in lockstep
    with the details' `orphaned_torrent_count`** (orphans among the non-excluded
    records, in `process_health_metrics`) and with `app._cleanup_records`'
    fallback, which applies this same predicate to the full list — when they
    disagree, the page, the stored subset and the sidebar badge each report a
    different number. Excluded orphans are counted into the details
    (`orphaned_excluded_count`) rather than carried here.
    """
    return f.get('status') == 'Orphaned' and not f.get('excluded')


def _is_dead_seed_torrent(f):
    return (
        not f.get('excluded')
        and f.get('imported')
        and f.get('status') != 'Orphaned'
        and f.get('tracker_health') == 'unregistered'
    )


def _is_pile_item(f):
    """On the Triage pile as a file record — the shovel counter's unit.

    Dead cross-seed registrations are also on the pile but are not file records:
    several can ride a single healthy carrier, so they are counted by hash in
    `dead_registration_hashes` instead.
    """
    return _is_not_imported_torrent(f) or _is_dead_seed_torrent(f)


def dead_registration_hashes(torrent_files):
    """Hashes of every dead cross-seed registration still riding a walked record.

    Deliberately does NOT skip excluded carriers, unlike `count_triage_items`,
    which answers a different question ("what does Triage list", where exclusion
    is a hide). Here the set is diffed scan-over-scan to award shovel credit, so
    dropping excluded carriers would make "add an exclusion pattern" read as
    "retired those registrations" and pay out for hiding — the one thing the
    counter's carve-outs exist to prevent. A hash leaves this set when the
    registration is actually gone from the client, not when it stops being
    displayed.
    """
    out = set()
    for f in torrent_files:
        for s in (f.get('dead_siblings') or []):
            if s.get('hash'):
                out.add(s['hash'])
    return out


def triage_row_keys(torrent_files):
    """The rows the Triage page will list, as three sets of row keys:
    `(not_imported, dead_seeds, dead_registrations)`. `count_triage_items` counts
    them, and `app._triage_rows_gone` says which left with a removal."""
    # Per registration, as the page groups (S05) — `torrent_record_key`.
    not_imported, dead_seeds, dead_reg = set(), set(), set()
    for f in torrent_files:
        if f.get('excluded'):
            continue
        # Dead siblings ride on any record, orphaned and imported ones included.
        for s in (f.get('dead_siblings') or []):
            if s.get('hash'):
                dead_reg.add(sources.registration_key(s.get('instance_id'), s['hash']))
        if _is_not_imported_torrent(f):
            not_imported.add(torrent_record_key(f) or f['path'])
        elif _is_dead_seed_torrent(f):
            dead_seeds.add(torrent_record_key(f) or f['path'])
    # A partially-imported torrent is triaged as not-imported, not as a dead
    # seed, and a hash already listed in its own right is not also a sibling row.
    dead_seeds -= not_imported
    dead_reg   -= (not_imported | dead_seeds)
    return not_imported, dead_seeds, dead_reg


def count_triage_items(torrent_files):
    """How many rows the Triage page will list — per torrent, not per file.

    The sidebar badge and the Next steps card both read this, so it has to
    reproduce app.workflows_triage's grouping exactly: not-imported torrents
    and imported dead seeds collapse to one row per hash (a season pack is one
    row, not twenty), and every dead cross-seed registration stashed in
    `dead_siblings` is its own removable row. Counting not-imported *files*
    instead — what the badge used to do — overcounted multi-file torrents and
    missed dead registrations entirely.

    Live re-verification can still drop rows that recovered, so this is the
    audit-time figure: what the page renders before /triage/verify lands.
    """
    not_imported, dead_seeds, dead_reg = triage_row_keys(torrent_files)
    return {
        'not_imported':      len(not_imported),
        'dead_seeds':        len(dead_seeds),
        'dead_registrations': len(dead_reg),
        'total':             len(not_imported) + len(dead_seeds) + len(dead_reg),
    }


def _not_imported_paths(torrent_files):
    return [f['path'] for f in torrent_files if _is_not_imported_torrent(f)]


# ---------------------------------------------------------------------------
# Main audit process
# ---------------------------------------------------------------------------

def _save_error_status(message):
    curr = db_load_results()
    curr["status"] = message
    db_save_results(curr)


# ---------------------------------------------------------------------------
# Source plausibility guard
# ---------------------------------------------------------------------------

# "Orphaned" is not a property of a file. It is the *absence of evidence* in one
# torrent-client API snapshot, joined to the filesystem by string equality of
# absolute paths, and acted on later by a bash script with no access to the
# client. Everything below exists because absence of evidence arrives by several
# routes that look identical from here — a client still loading its session, a
# rebuilt container with an empty session directory, a qui instance that did not
# answer, a WebUI that timed out on half the library — and every one of them
# ends with the whole torrent tree rendered in Cleanup, in green, under one
# `Select all`. Nothing else in auditorr stands between that and `rm`.

# Below this many torrents the proportional rules are noise: a four-torrent
# client dropping to one is a 75% collapse and also a completely ordinary
# Tuesday.
_GUARD_MIN_BASELINE = 25
# A scan that lost more than half of either count against the last scan that
# persisted. Deliberately blunt — the rule has to be explicable in the sentence
# the user is shown.
_GUARD_DROP_FRACTION = 0.5
# Torrents whose file listing failed *and* whose payload could not be found on
# disk. These are the ones with no evidence either way.
_GUARD_UNRESOLVED_FRACTION = 0.25
# S02, the user's decision 2 (a) in Phase 12 (2026-09-15). A collapse is measured
# against the largest count persisted in this many days, not only against the
# last scan that persisted — or a client losing torrents in instalments, or a
# pruning script run twice, passes each time: 100 → 60 → 36 is two 40% drops.
_GUARD_REFERENCE_DAYS = 7
_REFERENCE_FIELDS = ('torrent_count', 'file_map_size', 'torrent_files', 'media_files')

# Decision 1 (a): what a manual scan may accept. A change in what the client or
# the disk holds can be real — a library really does shrink — and accepting it
# stays one click away. Every other code is a read that failed, and asking for a
# scan is not authority to believe one: those refuse on every trigger.
_ACCEPTABLE_BY_HAND = frozenset({
    'torrent_count_collapse', 'file_map_collapse', 'client_blackout', 'disk_collapse',
})


def _pct(part, whole):
    return int(round(part * 100.0 / whole)) if whole else 0


def source_plausibility(report, baseline, disk_file_count=None):
    """Is this scan's view of the client trustworthy enough to act on?

    Returns None when it is, or {'code', 'message', 'detail'} when it is not.
    `disk_file_count` is the number of files the torrent-tree walk found, and is
    only needed for the blackout rule; pass None to run the rules that do not
    need the walk (so a hopeless scan can bail before paying for it).

    The rules, every one a manual scan refuses before every one it may accept
    (`_ACCEPTABLE_BY_HAND`), because the first anomaly is the answer:

      instances  an instance did not answer, or listed only part of its torrents
      blind      too much of the client could not be asked at all
      collapse   the client answered, but with far fewer torrents or files than
                 `baseline` — the reference, the largest counts persisted in
                 the last `_GUARD_REFERENCE_DAYS` days (`reference_counts`)
      blackout   the client claims nothing while the disk holds files

    **The order is load-bearing (CLEANUP C19).** The collapses used to run
    before `blind`, so a client mid-restart, listing 40% of its torrents with
    half their file lists unreadable, read as a collapse, and a manual scan
    accepted a failed read and restarted the reference window from it.

    `blackout` deliberately needs **no baseline**, because the worst case has
    none: a first-ever scan that lands while qBittorrent is still loading its
    session has nothing to compare against, and "compare against the previous
    scan" would wave it straight through.
    """
    torrents = int(report.get('torrent_count') or 0)
    mapped   = int(report.get('file_map_size') or 0)
    failed_instances = report.get('instances_failed') or []

    prev_torrents = int((baseline or {}).get('torrent_count') or 0)
    prev_mapped   = int((baseline or {}).get('file_map_size') or 0)

    if failed_instances:
        names = ', '.join(f.get('name', '?') for f in failed_instances[:3])
        return {
            'code': 'instances_unavailable',
            'message': (f"{len(failed_instances)} of {report.get('instances_total', '?')} "
                        f"torrent-client instance(s) did not answer, or listed only part of "
                        f"their torrents ({names}). Every torrent missing from the answer "
                        f"would have been classified as orphaned."),
            'detail': {'instances_failed': failed_instances},
        }

    unresolved = int(report.get('listing_unresolved') or 0)
    if torrents and unresolved > torrents * _GUARD_UNRESOLVED_FRACTION:
        return {
            'code': 'listings_unavailable',
            'message': (f"{unresolved} of {torrents} torrent(s) ({_pct(unresolved, torrents)}%) "
                        f"would not report their files, and their payload could not be found on "
                        f"disk either. There is no evidence either way about those files."),
            'detail': {'listing_unresolved': unresolved, 'torrent_count': torrents},
        }

    if prev_torrents >= _GUARD_MIN_BASELINE and \
            torrents < prev_torrents * (1 - _GUARD_DROP_FRACTION):
        return {
            'code': 'torrent_count_collapse',
            'message': (f"The torrent client reported {torrents} torrent(s), down from "
                        f"{prev_torrents} (the most in the last {_GUARD_REFERENCE_DAYS} days) — "
                        f"a {_pct(prev_torrents - torrents, prev_torrents)}% drop."),
            'detail': {'torrent_count': torrents, 'previous': prev_torrents},
        }

    if prev_mapped >= _GUARD_MIN_BASELINE and \
            mapped < prev_mapped * (1 - _GUARD_DROP_FRACTION):
        return {
            'code': 'file_map_collapse',
            'message': (f"The torrent client accounted for {mapped} file(s), down from "
                        f"{prev_mapped} (the most in the last {_GUARD_REFERENCE_DAYS} days) — "
                        f"a {_pct(prev_mapped - mapped, prev_mapped)}% drop."),
            'detail': {'file_map_size': mapped, 'previous': prev_mapped},
        }

    if disk_file_count and mapped == 0:
        return {
            'code': 'client_blackout',
            'message': (f"The torrent client accounted for no files at all, while the torrent "
                        f"directory holds {disk_file_count}. Every one of them would have been "
                        f"classified as orphaned."),
            'detail': {'disk_file_count': disk_file_count, 'torrent_count': torrents},
        }

    return None


def _reference_cutoff(now=None):
    return ((now or datetime.now()) - timedelta(days=_GUARD_REFERENCE_DAYS)).date().isoformat()


def reference_counts(points, baseline, now=None):
    """The counts a scan is measured against (S02, decision 2 (a)).

    The largest of each field persisted in the last `_GUARD_REFERENCE_DAYS`
    days, and the last persisted `baseline`. The baseline is folded in because
    every install upgrading into this has one and no points yet, and its first
    scan must not be waved through for want of them. A missing field reads 0,
    which no rule measures against.
    """
    cutoff = _reference_cutoff(now)
    ref = {f: int((baseline or {}).get(f) or 0) for f in _REFERENCE_FIELDS}
    for point in points or []:
        if str(point.get('day') or '') >= cutoff:
            for f in _REFERENCE_FIELDS:
                ref[f] = max(ref[f], int(point.get(f) or 0))
    return ref


def advance_reference(points, counts, now=None, reset=False):
    """`points` with a persisted scan's `counts` folded in.

    One point a day holding that day's largest counts, pruned to the window, so
    the stored row is at most `_GUARD_REFERENCE_DAYS + 1` small dicts — never
    per-file data. `reset`: a manual scan accepted a change, and the window
    restarts from this scan, or the next scheduled scan would refuse the same
    drop again.
    """
    day = counts.get('day') or (now or datetime.now()).date().isoformat()
    cutoff = _reference_cutoff(now)
    earlier = [] if reset else [p for p in points or [] if str(p.get('day') or '') >= cutoff]
    today = {'day': day}
    for f in _REFERENCE_FIELDS:
        today[f] = max([int(counts.get(f) or 0)] +
                       [int(p.get(f) or 0) for p in earlier if p.get('day') == day])
    return sorted([p for p in earlier if p.get('day') != day] + [today], key=lambda p: p['day'])


def _root_state(path):
    """A root before its walk: configured, and a directory. No walk counts yet."""
    return {'configured': bool(path), 'exists': bool(path) and os.path.isdir(path)}


def filesystem_plausibility(root, block, reference, file_map_size=0):
    """S03 — can one root's walk be believed? None, or an anomaly shaped like
    `source_plausibility`'s.

    `root` is 'torrents' or 'media', and is all that is said about where: the
    anomaly is persisted and reaches /api/debug/report, so it carries a root's
    name and counts, never its path.

      root_missing     a configured root that is not a directory inside the
                       container — walked, it read as an empty tree
      root_unlistable  a directory within `_UNLISTABLE_SHALLOW_DEPTH` segments of
                       the root could not be listed: at a category or release
                       depth it hides whole releases. Deeper ones are counted on
                       the report and in the status line, not refused
      disk_collapse    the walk found far fewer files than the reference; or the
                       torrent folder is empty while the client accounts for
                       files in it, which needs no baseline for the reason
                       `client_blackout` needs none — the worst case, a first
                       scan landing on an empty bind mount, has none

    A block with no walk counts yet (the check before the walks) runs only the
    first rule. An unconfigured root is not a missing one.
    """
    block = block or {}
    label = 'torrent' if root == 'torrents' else 'media'
    if block.get('configured') and not block.get('exists'):
        return {
            'code': 'root_missing',
            'message': (f"The {label} folder is not there — it does not exist inside the "
                        f"container, or is not a folder. Walked, it would have read as empty."),
            'detail': {'root': root},
        }
    if 'files' not in block:
        return None
    if block.get('unlistable_shallow'):
        return {
            'code': 'root_unlistable',
            'message': (f"{block['unlistable_shallow']} folder(s) at a category or release "
                        f"level in the {label} folder could not be listed. Everything under "
                        f"them would have been missing from the scan."),
            'detail': {'root': root, 'unlistable': block.get('unlistable', 0),
                       'unlistable_shallow': block['unlistable_shallow'],
                       'files': block.get('files', 0)},
        }
    files = int(block.get('files') or 0)
    ref = int((reference or {}).get('torrent_files' if root == 'torrents' else 'media_files') or 0)
    if ref >= _GUARD_MIN_BASELINE and files < ref * (1 - _GUARD_DROP_FRACTION):
        return {
            'code': 'disk_collapse',
            'message': (f"The {label} folder holds {files} file(s), down from {ref} (the most "
                        f"in the last {_GUARD_REFERENCE_DAYS} days) — a {_pct(ref - files, ref)}% drop."),
            'detail': {'root': root, 'files': files, 'previous': ref},
        }
    if root == 'torrents' and files == 0 and file_map_size >= _GUARD_MIN_BASELINE:
        return {
            'code': 'disk_collapse',
            'message': (f"The torrent folder is empty, while the torrent client accounts for "
                        f"{file_map_size} file(s) in it."),
            'detail': {'root': root, 'files': 0, 'file_map_size': file_map_size},
        }
    return None


# Serializes read-modify-write of the scan marker between the audit thread
# (phase transitions) and the memory sampler thread (periodic RSS updates).
_marker_lock = threading.Lock()


def _phase_memory(kernel):
    """`(rss_mb, hwm_mb)` as a phase begins. `hwm_mb` is the kernel's peak since
    the scan's reset, read with RSS in one pass of /proc (`rss_and_peak_mb`),
    or None where the reset was refused (`peak_source` 'sampled'): there VmHWM
    is the process's peak, not the scan's."""
    return rss_and_peak_mb() if kernel else (process_rss_mb(), None)


def _phase_entry(message, t, rss, hwm):
    """One `phase_history` entry, as the phase begins (for the debug report's
    field testers, 2026-11-16).

    `t` is seconds since the scan started (`scan_clock`, monotonic) to 0.01 s,
    so a phase's length is the next entry's `t` less its own; `at` is the wall
    clock to the second, kept for anything that reads it. `rss_mb` is RSS now
    and `hwm_mb` the scan's peak so far (`_phase_memory`), so the phase that
    raised the peak is the one after which `hwm_mb` jumps.
    """
    return {'message': message, 'rss_mb': rss,
            'at': datetime.now().isoformat(timespec='seconds'), 't': t, 'hwm_mb': hwm}


def _enter_phase(phase, message):
    """Advance the scan to a new phase: update state, log RSS, and persist the
    scan marker so a process killed mid-scan (OOM, container restart) leaves
    evidence of exactly where it died for the next boot to report."""
    now = time.monotonic()
    state = get_state()
    clock = state.get('scan_clock')
    rss, hwm = _phase_memory(state.get('peak_source') == 'kernel')
    set_state(status_message=message, phase=phase)
    log.info(f"Audit: {message}" + (f" (rss={rss} MB)" if rss is not None else ""))
    hist = (state.get('phase_history') or []) + [_phase_entry(
        message, round(now - clock, 2) if clock is not None else None, rss, hwm)]
    set_state(phase_history=hist[-30:])
    try:
        with _marker_lock:
            marker = db_get_meta('scan_marker') or {}
            marker['phase']  = message
            marker['rss_mb'] = rss
            db_set_meta('scan_marker', marker)
    except Exception as e:
        log.warning(f"Could not update scan marker: {e}")


def _memory_sampler(stop_event, interval=20):
    """Sample RSS during a scan: persist breadcrumbs into the scan marker so an
    OOM-killed scan leaves a memory reading from seconds before death (the
    in-memory log buffer dies with the process — SQLite survives), and log
    warnings while there is still time to read them when usage approaches the
    container limit or host memory runs out."""
    warned = set()
    while not stop_event.wait(interval):
        rss = process_rss_mb()
        if rss is None:
            continue  # non-Linux dev machine
        try:
            with _marker_lock:
                marker = db_get_meta('scan_marker')
                if marker:
                    # The scan's own peak so far where the kernel keeps it (SC7),
                    # so a scan killed mid-way leaves it for its aborted row.
                    peak = (peak_rss_since_reset_mb() if marker.get('peak_from_kernel')
                            else None) or rss
                    marker['last_rss_mb']    = rss
                    marker['peak_rss_mb']    = max(peak, marker.get('peak_rss_mb') or 0)
                    marker['last_sample_at'] = datetime.now().isoformat(timespec='seconds')
                    db_set_meta('scan_marker', marker)
        except Exception:
            pass
        limit = (container_memory() or {}).get('limit_mb')
        if limit:
            pct = rss * 100 // limit
            for threshold in (95, 85):
                if pct >= threshold and threshold not in warned:
                    warned.add(threshold)
                    log.warning(
                        f"Memory pressure: scan is using {rss} MB — {pct}% of the container's "
                        f"{limit} MB limit. If the scan dies here it was OOM-killed; raise the "
                        f"memory limit or add exclusions for large structural directories.")
                    break
        else:
            avail = host_available_mb()
            if avail is not None and avail < 400 and 'host' not in warned:
                warned.add('host')
                log.warning(
                    f"Memory pressure: host has only {avail} MB available — the host OOM killer "
                    f"may terminate the scan (no container memory limit is set).")


def _scan_peak_rss():
    """The scan's peak RSS, persisted onto its audit_runs row.

    SCAN SC7: the kernel's VmHWM, which `run_audit_process` restarts as the scan
    begins (`peak_from_kernel` on the marker says it did), so it holds the real
    peak. It used to be the highest of the sampler's readings, one every 20 s,
    so a scan under 20 s stored its RSS at save time and a longer one whichever
    reading came nearest its peak. That stays the answer where the reset can't
    be made (not Linux, a /proc that won't take the write)."""
    try:
        marker = db_get_meta('scan_marker') or {}
        if marker.get('peak_from_kernel'):
            peak = peak_rss_since_reset_mb()
            if peak:
                return peak
        return marker.get('peak_rss_mb') or process_rss_mb()
    except Exception:
        return None


class _PublishFailed(Exception):
    """The scan computed a whole answer and could not store it (S04).

    The publish is one transaction, so a failure part-way rolls the whole thing
    back: the *previous* generation is still whole and readable, which is the
    point. This exists to say so in the run record rather than reporting a
    generic `Audit error`, and — like `_SourceAnomaly` — to leave the crash-loop
    breaker alone: the process declined to write, it did not die.
    """


class _SourceAnomaly(Exception):
    """The client's answer is not trustworthy enough to classify orphans from.

    Carried as an exception purely so the happy path stays linear — it is not an
    error in the sense the other handlers mean. The scan exits *normally*, which
    matters: `run_audit_process`'s `finally` clears `scan_marker`, and a marker
    left behind is read at the next boot as a process killed mid-scan and counts
    toward `consecutive_aborted_scans`. At two, automatic scanning stops. A
    safety guard that disabled scanning would be a worse bug than the one it
    guards against.
    """

    def __init__(self, anomaly):
        super().__init__(anomaly['message'])
        self.anomaly = anomaly


def _accept_or_refuse(anomaly, trigger):
    """Raise `_SourceAnomaly` unless there is none, or a manual scan may accept it."""
    if not anomaly:
        return None
    if trigger != 'manual' or anomaly['code'] not in _ACCEPTABLE_BY_HAND:
        raise _SourceAnomaly(anomaly)
    log.warning("Source anomaly on a manual scan, accepted as a real change: %s",
                anomaly['message'])
    return anomaly


def _guard_scan(report, baseline, trigger, disk_file_count=None):
    """Raise `_SourceAnomaly` if this scan must not persist; else return an
    anomaly a manual scan accepted, or None.

    The user's decision 1 (a) in Phase 12 (2026-09-15). A manual scan used to be
    the override for every rule, on the watchdog's precedent that explicit intent
    wins — a failed instance included, so Triage, Backfill, the health score and
    the change log read a scan missing a whole instance as the truth (S02). It
    still accepts a change in what the client or the disk holds
    (`_ACCEPTABLE_BY_HAND`), and never a read that failed: an instance that did
    not answer or listed short, listings that could not be read, a root that is
    missing or could not be listed. Startup accepts nothing — a startup scan
    following a container rebuild is exactly the case the guard exists for.
    """
    return _accept_or_refuse(source_plausibility(report, baseline, disk_file_count), trigger)


def _guard_filesystem(root, block, reference, trigger, file_map_size=0):
    """`_guard_scan` for one root's walk (S03), with the same exit."""
    return _accept_or_refuse(
        filesystem_plausibility(root, block, reference, file_map_size), trigger)


# What a refusal tells the user to do. A change a manual scan may accept says so;
# a failed read says what to fix instead, because a manual scan will not accept
# it (decision 1 (a)) and "run a scan manually" would not help.
_ACCEPT_BY_HAND_TEXT = "If this is expected, run a scan manually to accept it."
_ANOMALY_FIXES = {
    'instances_unavailable': ("Check that every qui instance is connected and answering, then "
                              "scan again. A manual scan will not accept a listing that failed. "
                              "An instance you no longer use can be disabled in qui, and "
                              "auditorr will leave it out."),
    'listings_unavailable':  ("Check the torrent path mapping (Remote and Local torrent path) and "
                              "that the client is answering, then scan again. A manual scan will "
                              "not accept listings that failed."),
    'root_missing':          ("Check that the folder is mounted into the container — an array or a "
                              "network share that has not finished mounting looks like this — then "
                              "scan again. A manual scan will not accept a missing folder."),
    'root_unlistable':       ("Check that the user auditorr runs as can read the folder, then scan "
                              "again. A manual scan will not accept a folder it could not list. "
                              "Recycle bins, snapshots and lost+found are already left out; "
                              "any other folder that is meant to stay unreadable can be added "
                              "to Excluded Files & Folders instead."),
}


def _record_source_anomaly(anomaly, trigger, cfg, scan_start, persist=True):
    """Report a refused scan and leave every stored figure as it was."""
    fix = (_ACCEPT_BY_HAND_TEXT if anomaly['code'] in _ACCEPTABLE_BY_HAND
           else _ANOMALY_FIXES.get(anomaly['code'], "Fix the cause, then scan again."))
    msg = (f"Source anomaly: {anomaly['message']} Nothing from this scan was saved — "
           f"the file lists, health score and change log still describe the last "
           f"scan that completed. {fix}")
    log.warning(msg)
    try:
        db_set_meta('last_source_anomaly', {
            'at':      datetime.now().isoformat(timespec='seconds'),
            'trigger': trigger,
            'code':    anomaly['code'],
            'message': anomaly['message'],
            'detail':  anomaly.get('detail') or {},
        })
    except Exception as e:
        log.warning(f"Could not record source anomaly: {e}")
    if persist:
        _save_error_status(msg)
        db_save_audit(trigger, None, 'anomaly', msg, {},
                      source=cfg.get('TORRENT_SOURCE', 'qbit'),
                      duration_seconds=round(time.time() - scan_start, 1),
                      peak_rss_mb=_scan_peak_rss())
    # The process is healthy — it declined to write, it did not die. Leaving the
    # crash-loop streak standing would let a run of anomalies trip the breaker.
    try:
        db_set_meta('consecutive_aborted_scans', 0)
    except Exception:
        pass
    # The code rides the state so the startup retry can tell a missing root
    # (minutes to mount) from a client still loading its session (seconds).
    set_state(status_message=msg, last_scan_status="error", anomaly_code=anomaly['code'])


# How long a scan waits, once its walks are done, for the arrs' answer to the
# Unmanaged stamp. Past it the stamp is skipped (`unreachable`): a slow arr
# mustn't hold up a scan, and its files stay Not seeded, as they were drawn
# before the stamp existed.
_ARR_PATHS_WAIT = 60


def _prune_unit_sums(prune_on, arr_check, claims, units, inode_map, duplicate_map, media_root):
    """Prune's pass over the inode map (PRUNE P3), while the scan still holds it.

    None when there's no row to build: Prune off, an arr that didn't answer in
    full (R1), or the pass failed, which is logged and which
    `_prune_scan_pieces` reads as a row that couldn't be built."""
    if not prune_on or arr_check != 'ok':
        return None
    try:
        return prune.unit_sums(inode_map, duplicate_map, claims, units, media_root)
    except Exception as e:
        log.warning("Prune: could not sum its units: %s", type(e).__name__)
        return None


_BASELINE_STORED = set()     # database files known to hold P14's baseline


def _prune_wants_baseline():
    """Whether this scan records Prune's one-time baseline (P14): only until one
    is stored. Once one is, this process never asks again (by database file, so
    a test's fresh database is asked). A database that can't say reads as
    stored, so a scan never pays for one on a guess."""
    import db as _db
    where = _db.DB_FILE
    if where in _BASELINE_STORED:
        return False
    try:
        stored = db_has_upload_baseline()
    except Exception as e:
        log.warning("Prune: could not read its upload baseline: %s", type(e).__name__)
        return False
    if stored:
        _BASELINE_STORED.add(where)
    return not stored


def _prune_scan_pieces(cfg, prune_on, claims, units, arr_check, sums, aliases):
    """`(row, upload plan)` for the publish (PRUNE), once the scan has dropped
    the inode map, so none of it adds to the scan's peak. With Prune off, a stub
    row and no plan, at no cost. With the arrs not all answering, a row that
    says so (the page reads it as "couldn't check", R1), but the upload point is
    still taken: it's the client's, and a day missed is a day the windows can't
    see. Today's point is looked for before any total is hashed: most scans
    aren't the day's first."""
    if not prune_on:
        return {'version': prune.PRUNE_ROW_VERSION, 'enabled': False}, None
    plan = None
    try:
        today = datetime.now().date()
        stored = db_load_upload_points()
        if not any(day == today.isoformat() for day, _blob in stored):
            plan = prune.plan_upload_point(today, prune.current_totals(claims), stored)
        # P14's baseline rides the same plan, so it's written by the same
        # publish, on or after the first point's day (this scan takes the first
        # point when there's none): the page reads it as when the upload before
        # that point stopped.
        if claims.last is not None:
            plan = plan or {'write': {}, 'delete': []}
            plan['baseline'] = (today.isoformat(),
                                prune.encode_point(prune.last_activity_map(claims)))
        del stored
    except Exception as e:
        log.warning("Prune: could not take today's upload point: %s", type(e).__name__)
    if arr_check != 'ok':
        return {'version': prune.PRUNE_ROW_VERSION, 'enabled': True,
                'unavailable': 'arr_' + str(arr_check)}, plan
    if sums is None:
        return {'version': prune.PRUNE_ROW_VERSION, 'enabled': True,
                'unavailable': 'error'}, plan
    t0 = time.monotonic()
    try:
        row, stats = prune.build_prune_row(sums, claims, units, aliases=aliases)
    except Exception as e:
        log.warning("Prune: could not build its row: %s", type(e).__name__)
        return {'version': prune.PRUNE_ROW_VERSION, 'enabled': True,
                'unavailable': 'error'}, plan
    row['enabled'] = True
    log.info("Prune: %d unit(s) in %d group(s), %d registration(s), %d file(s) joined, "
             "%.2fs + %.2fs", stats['units'], stats['groups'], stats['registrations'],
             stats['joined_files'], sums.secs, time.monotonic() - t0)
    return row, plan


def _ask_arrs_meanwhile(cfg, units=None):
    """Start `arr.fetch_arr_managed_paths` on a thread; return `(answer, still_asking)`.

    `units`, a `prune.UnitIndex` when Prune is on, is filled on the same thread
    (PRUNE P5), so the unit of each file costs the scan no wall time.

    The scan asks while it walks the disk: the arrs usually answer well inside
    the walks, so the stamp costs it no time unless the arrs are
    slower than both walks. `answer()` waits up to `_ARR_PATHS_WAIT` and is
    `(None, 'unreachable')` past it or on any failure.

    `answer(timing)` also fills `timing` with how the ask went, for the debug
    report's `arr_ask` (2026-11-16): `secs` the arrs took (None if still
    asking when the scan gave up), `files` in the answer (None without one),
    `check`, `waited_secs` the scan waited for it, and `timed_out`. Sonarr is a
    request per series, so a library of thousands of series can near the
    cap, which a small library's arrs answer too fast to show.
    """
    box = {}

    def run():
        start, got = time.monotonic(), None
        try:
            got = (fetch_arr_managed_paths(cfg) if units is None
                   else fetch_arr_managed_paths(cfg, units=units))
        except Exception as e:
            log.warning("Could not ask the arrs which files they hold: %s", type(e).__name__)
        # One assignment, so `answer()` reads the answer and its time together.
        box['done'] = (got, time.monotonic() - start)

    t = threading.Thread(target=run, daemon=True, name='audit-arr-paths')
    t.start()

    def answer(timing=None):
        start = time.monotonic()
        t.join(_ARR_PATHS_WAIT)
        waited = time.monotonic() - start
        done = box.get('done')
        managed, check = (done and done[0]) or (None, 'unreachable')
        if timing is not None:
            timing.update(secs=round(done[1], 2) if done else None,
                          files=len(managed) if managed is not None else None,
                          check=check, waited_secs=round(waited, 2),
                          timed_out=done is None and t.is_alive())
        return managed, check
    return answer, t.is_alive


# SCAN SC3. The cyclic collector's third threshold for the length of a scan. A
# scan builds millions of containers that all live until it ends, and every
# full collection walks all of them and frees nothing: 22 passes and about 5 s
# of a 40 s scan at 650,000 files. With the third threshold this high, full
# passes wait for the `gc.collect()` the scan already ends with. The first two
# are left as they are, so young collections carry on, for request threads too.
# The setting is the process's, so `run_audit_process` puts the old one back in
# its `finally`. Re-measure if the image leaves Python 3.12: the collector
# differs between versions.
SCAN_GC_FULL_THRESHOLD = 1_000_000


def run_audit_process(trigger=None, persist_source_errors=True):
    cfg = db_load_config()
    # Accept trigger as parameter so callers can pass it explicitly,
    # avoiding a race between set_state(trigger=...) and reading it back
    if trigger is None:
        trigger = get_state().get('trigger', 'manual')
    scan_start = time.time()
    # The phase history's clock (`t`), read with `scan_start` so the last
    # phase runs to `last_scan_duration`. Monotonic: a clock step can't make a
    # phase read negative.
    scan_clock = time.monotonic()
    # SCAN SC7: the kernel's peak, restarted here, is the scan's own. Before
    # the scan's first state write, which says whether it was (`peak_source`:
    # where the reset is refused, the stored peak is the sampler's).
    peak_from_kernel = reset_peak_rss()
    # The listing is the history's first phase, at t 0. Seeded here rather
    # than through `_enter_phase`, which writes the scan marker: the marker's
    # first write is the one below.
    rss, hwm = _phase_memory(peak_from_kernel)
    set_state(is_scanning=True, progress=0, scanned_files=0, total_files=0,
              status_message="Connecting to torrent source...", last_scan_status="running",
              phase="connecting", anomaly_code=None, arr_ask=None,
              peak_source='kernel' if peak_from_kernel else 'sampled', scan_clock=scan_clock,
              phase_history=[_phase_entry("Connecting to torrent source...", 0.0, rss, hwm)])
    try:
        db_set_meta('scan_marker', {
            'started_at': datetime.now().isoformat(timespec='seconds'),
            'trigger':    trigger,
            'pid':        os.getpid(),
            'phase':      'Connecting to torrent source...',
            'peak_from_kernel': peak_from_kernel,
        })
    except Exception as e:
        log.warning(f"Could not write scan marker: {e}")
    sampler_stop = threading.Event()
    threading.Thread(target=_memory_sampler, args=(sampler_stop,), daemon=True,
                     name="audit-memory-sampler").start()
    # SCAN SC3. Full collections wait for the scan's end; see
    # SCAN_GC_FULL_THRESHOLD. The last statement before the `try`, so nothing
    # can raise between raising the threshold and the `finally` that puts the
    # process's own back.
    gc_thresholds = gc.get_threshold()
    gc.set_threshold(gc_thresholds[0], gc_thresholds[1], SCAN_GC_FULL_THRESHOLD)
    try:
        # The arrs' file paths, for the library map's Unmanaged stamp, asked
        # while the disk is walked.
        # Prune (PRUNE P4/P5): which torrents share a file, and each arr file's
        # unit, recorded only when Prune is on; a scan without it pays nothing.
        prune_on = prune.prune_enabled(cfg)
        claims = prune.ClaimGroups(track_last=_prune_wants_baseline()) if prune_on else None
        units = prune.UnitIndex() if prune_on else None
        arr_answer, arr_asking = _ask_arrs_meanwhile(cfg, units=units)
        # Save roots of listings that failed with nothing found on disk — in
        # memory only, never on the persisted report (see `unverified_spec`).
        unresolved_roots = []
        # And the folders claimed whole by the disk fallback (C26), likewise.
        fallback_roots = []
        # The folders the client saves into (C27). A backend that asked sets
        # `unknown`; one that never touched it reads as unknown, never as "none".
        save_scope = {'dirs': set()}
        fetch_extra = {'claims': claims} if claims is not None else {}
        qbit_file_map, trackers, tracker_snapshot, source_report = sources.fetch_file_map(
            cfg, unresolved_roots=unresolved_roots, fallback_roots=fallback_roots,
            save_scope=save_scope, **fetch_extra)
        empty_dirs = [] if save_scope.get('unknown') is False else None
        set_state(source_file_count=len(qbit_file_map))
        # Everything downstream treats "no client entry for this path" as proof
        # of orphanhood. Check the client's answer against the counts last
        # believed *before* paying for two full filesystem walks — the collapse
        # and blind rules need neither.
        source_baseline  = db_get_meta('source_baseline')
        reference_points = db_get_meta('source_reference')
        reference        = reference_counts(reference_points, source_baseline)
        # Anomalies a manual scan accepted. Any one restarts the reference window
        # from this scan once it persists (decision 2 (a)).
        accepted = [_guard_scan(source_report, reference, trigger)]
        # S03 — the filesystem half of R1. A root that is not there is free to
        # check, so both are checked before either walk: a hopeless scan pays for
        # neither, and a missing root never walks as an empty tree.
        filesystem = {'torrents': _root_state(cfg.get('LOCAL_PATH', '')),
                      'media':    _root_state(cfg.get('MEDIA_PATH', ''))}
        for root in ('torrents', 'media'):
            _guard_filesystem(root, filesystem[root], reference, trigger)
        total_ref = [0]
        set_state(total_files=0)
        _enter_phase("disk", "Scanning torrent directory...")
        inode_map          = {}
        exclusion_patterns = expand_exclusion_patterns(cfg)
        compiled_excl      = compile_exclusions(exclusion_patterns)
        torrent_key_order, scanned, torrent_errors, _ = _walk_directory(
            cfg.get('LOCAL_PATH',''), 'Torrent', inode_map, qbit_file_map, 0, 0,
            exclusion_patterns=exclusion_patterns, total_ref=total_ref,
            compiled_exclusions=compiled_excl, walk_report=filesystem['torrents'],
            empty_dirs=empty_dirs,
            protected_dirs=protected_dirs(save_scope['dirs'], cfg.get('LOCAL_PATH', '')),
            claims=claims)
        del save_scope
        # The blackout rule needs the disk side — "the client claims nothing
        # while LOCAL_PATH holds files" — so it runs at the first point that
        # number exists, and before the media walk, the assemble phase and every
        # write. On a manual scan this re-reports an anomaly the pre-walk call
        # already accepted; the second line carries the disk count. The torrent
        # root's own checks run here too, for the same reason.
        accepted.append(_guard_scan(source_report, reference, trigger,
                                    disk_file_count=len(torrent_key_order)))
        accepted.append(_guard_filesystem(
            'torrents', filesystem['torrents'], reference, trigger,
            file_map_size=int(source_report.get('file_map_size') or 0)))
        # SCAN SC5. Only the torrent walk reads the client's file map: the two
        # guards above read the report's counts, and the media walk asks the
        # client nothing. Released here (~200 MB at 650K files), not after
        # the media walk, which is handed no map. Past this line the name is
        # unbound until the `finally` assigns it, and the MemoryError handler's
        # `del` expects that.
        del qbit_file_map
        _enter_phase("disk", "Scanning media directory...")
        media_key_order, _, media_errors, oldest_media_mtime = _walk_directory(
            cfg.get('MEDIA_PATH',''), 'Media', inode_map, None, scanned, 0,
            exclusion_patterns=exclusion_patterns, total_ref=total_ref,
            compiled_exclusions=compiled_excl, walk_report=filesystem['media'])
        # The media root's checks: after its walk, before the assemble phase and
        # every write.
        accepted.append(_guard_filesystem('media', filesystem['media'], reference, trigger))
        # Counts and booleans per root, named — never a path: the report is
        # persisted and reaches /api/debug/report.
        source_report['filesystem'] = filesystem
        stat_errors = torrent_errors + media_errors
        _enter_phase("post", "Detecting duplicates...")
        duplicate_map = _build_duplicate_map(inode_map)
        # The library map's Unmanaged state: unseeded files no arr holds,
        # stamped as the records are built. Only on a whole answer from every
        # arr; otherwise nothing is stamped and those files stay Not seeded
        # (R1), which Last scan says.
        if arr_asking():
            _enter_phase("post", "Asking Sonarr and Radarr which files they hold...")
        # How long the arrs took, for the debug report: counts and seconds
        # only, never an instance's name or address.
        arr_ask = {}
        managed, unmanaged_check = arr_answer(arr_ask)
        set_state(arr_ask=arr_ask)
        log.info("Audit: Sonarr/Radarr file list: check=%s files=%s secs=%s waited_secs=%s "
                 "timed_out=%s", arr_ask['check'], arr_ask['files'], arr_ask['secs'],
                 arr_ask['waited_secs'], arr_ask['timed_out'])
        if unmanaged_check == 'unreachable':
            log.info("Audit: Sonarr/Radarr didn't all answer, so no library file is marked unmanaged this scan")
        stamp_counts = {'unmanaged': 0, 'extra_links': 0}
        # Each top-level torrent folder's registrations, for the exclusion
        # suggestions; filled by the whole-torrent pass, which reads them anyway.
        torrent_folders = {}
        # Each unlinked library file's key, for the next scan to tell one that
        # moved from one that's new (New in the library); stored in the publish.
        unlinked_keys = array('q')
        _enter_phase("post", "Assembling file records...")
        _unverified = unverified_spec(source_report, unresolved_roots)
        torrent_files_data, media_files_data = _assemble_records(
            torrent_key_order, media_key_order, inode_map, duplicate_map,
            compiled_exclusions=compiled_excl, unverified=_unverified,
            unmanaged=unmanaged_test(managed, cfg.get('MEDIA_PATH', '')) if managed is not None else None,
            counts=stamp_counts, torrent_folders=torrent_folders, unlinked_keys=unlinked_keys)
        del managed
        # Prune's units (PRUNE P3–P5), from the inode map before it goes. Only
        # on a whole answer from every arr: a unit of an instance that didn't
        # answer would be missing, and its torrents with it (R1).
        prune_sums = _prune_unit_sums(prune_on, unmanaged_check, claims, units, inode_map,
                                      duplicate_map, cfg.get('MEDIA_PATH', ''))
        unmanaged_count = stamp_counts['unmanaged']
        extra_link_count = stamp_counts['extra_links']
        del torrent_key_order, media_key_order, inode_map, duplicate_map
        # Its row and today's upload point, after the drop: not at the peak.
        prune_row, upload_plan = _prune_scan_pieces(
            cfg, prune_on, claims, units, unmanaged_check, prune_sums,
            tracker_snapshot.get('_aliases'))
        del claims, units, prune_sums
        if _unverified:
            log.warning("Audit: %d orphaned file(s) marked unverified — the client could not "
                        "be fully asked on this scan (%s)",
                        sum(1 for f in torrent_files_data if f.get('unverified')),
                        'an instance did not answer' if _unverified['all']
                        else f"{len(_unverified['roots'])} unresolved save path(s)")
        unchecked_folders = cleanup_unchecked_folders(fallback_roots, cfg.get('LOCAL_PATH', ''))
        empty_folders = cleanup_empty_folders(empty_dirs, cfg.get('LOCAL_PATH', ''))
        del fallback_roots
        _enter_phase("post", "Computing health metrics...")
        # Prize-layer inputs that only exist outside the file records: seeding
        # time rides the source layer's torrent list, oldest_media_age_days the
        # walk's own stat calls. Age is stored, not the timestamp — the ladder
        # wants "how long have you had this", and a stored age cannot drift into
        # the future if the clock moves.
        # The compact Dedupe row's two lists, which the badge's count reads too:
        # one pass over every record, not two (SCAN SC11).
        dedupe_lists = dedupe_row(torrent_files_data, media_files_data)
        _extra_details = {
            'seed_byte_secs': tracker_snapshot.get('_seed_byte_secs', 0),
            'max_seed_secs':  tracker_snapshot.get('_max_seed_secs', 0),
            'oldest_media_age_days': (
                max(0, int((time.time() - oldest_media_mtime) // 86400))
                if oldest_media_mtime else 0),
            # The groups the Dedupe page lists (Phase 14) — the sidebar badge's
            # number. `duplicate_count` counts files and feeds the health score,
            # the change log, Singleton and Clone Hunter, so it stays as it is;
            # the badge reads this and falls back to it where absent.
            'dedupe_group_count': dedupe_group_count(dedupe_lists['torrents'], dedupe_lists['media'], cfg),
            # Cleanup's "couldn't check inside these folders" notice (C26). The
            # count rides the details, which reach the debug report; the folder
            # names ride `cleanup_folders`, which doesn't.
            'cleanup_unchecked_count': len(unchecked_folders),
            # Empty folders (C27), and whether they could be looked for at all.
            'empty_folder_count': len(empty_folders),
            'empty_folders_unknown': empty_dirs is None,
            # The library map's free space: two system calls, counts only.
            'disk_space': disk_space(cfg.get('LOCAL_PATH', ''), cfg.get('MEDIA_PATH', '')),
            # The Unmanaged stamp, and whether the arrs answered for it
            # ('ok', 'none' with no arr configured, 'unreachable'). Last scan
            # says so when they didn't.
            'unmanaged_check': unmanaged_check,
            'unmanaged_count': unmanaged_count,
            # Library files an arr holds that are also linked at a path no arr
            # holds (`_mark_extra_links`). Looked for only when the arrs
            # answered, as Unmanaged is.
            'extra_link_count': extra_link_count,
        }
        # The history point is staged rather than written: it joins the publish
        # below, because the hourly/daily series accumulates and a point left
        # behind by a publish that failed is the fiction CLEANUP §10 refuses.
        staged_history = []
        dashboard_stats    = process_health_metrics(media_files_data, torrent_files_data, cfg,
                                                    extra_details=_extra_details,
                                                    history_sink=staged_history.append)
        # Announce hosts that are one tracker (`sources.TrackerTally`): folded
        # out of every per-tracker number, kept in the file records.
        tracker_aliases    = tracker_snapshot.get('_aliases') or {}
        cross_seed_stats   = _compute_cross_seed_stats(media_files_data, tracker_aliases)
        tracker_file_stats = _compute_tracker_file_stats(torrent_files_data, tracker_aliases)
        # The source's per-tracker torrent counts and announce health, for the
        # Trackers page's Torrents column and its health card.
        for host, snap in tracker_snapshot.items():
            if host.startswith('_') or not isinstance(snap, dict) or 'torrents' not in snap:
                continue
            fs = tracker_file_stats.get(host)
            if fs is None:
                continue
            fs['torrent_count']      = snap.get('torrents', 0)
            fs['not_working_count']  = snap.get('not_working', 0)
            fs['unregistered_count'] = snap.get('unregistered', 0)
            if snap.get('msg'):
                fs['health_msg'] = snap['msg']
        not_imported_paths = _not_imported_paths(torrent_files_data)
        if cross_seed_stats:
            dashboard_stats['cross_seed_stats'] = cross_seed_stats

        result = {
            "trackers":           trackers,
            "status":             "ok",
            "dashboard":          dashboard_stats,
            "tracker_file_stats": tracker_file_stats,
            "tracker_aliases":    tracker_aliases,
            "not_imported_paths": not_imported_paths,
        }
        # The upload snapshot, augmented with per-tracker file health stats so
        # daily seeding/orphaned trends can be plotted from the same rows.
        # **Built here, written in the publish below** (S04): it is a
        # *differenced* series, so a row stored for a scan whose file lists never
        # landed is a dip the next scan silently spends as one enormous upload
        # day — CLEANUP §10's argument, arriving through a partial publish
        # instead of a refused scan.
        upload_snapshot = None
        try:
            aug = {k: (dict(v) if isinstance(v, dict) else v) for k, v in tracker_snapshot.items()}
            # The counts are history worth keeping; the tracker's message is the
            # page's, and one per tracker per scan would only grow the table.
            for v in aug.values():
                if isinstance(v, dict):
                    v.pop('msg', None)
            for tracker, fstats in tracker_file_stats.items():
                if tracker not in aug:
                    aug[tracker] = {'uploaded': 0, 'seeding_size': 0}
                aug[tracker]['seeding_size']       = fstats['seeding_size']
                aug[tracker]['seeding_count']      = fstats['seeding_count']
                aug[tracker]['orphaned_size']      = fstats['orphaned_size']
                aug[tracker]['orphaned_count']     = fstats['orphaned_count']
                aug[tracker]['not_imported_size']  = fstats['not_imported_size']
                aug[tracker]['not_imported_count'] = fstats['not_imported_count']
            # Library-wide stats (hardlinked %, duplicates) have no per-tracker
            # breakdown — stored under a '_'-prefixed key, which every tracker
            # loop already skips. Feeds the dashboard card trend sparklines.
            det = dashboard_stats['current']['details']
            aug['_library'] = {
                'hardlinked_media_size': det['hardlinked_media_size'],
                'total_media_size':      det['total_media_size'],
                'duplicate_size':        det['duplicate_size'],
            }
            upload_snapshot = aug
        except Exception as e:
            log.warning(f"Could not build upload snapshot: {e}")

        # Compute diff against compact signatures of the previous scan — BEFORE overwriting.
        # Signatures are {path: bitmask}, so this never deserializes the previous full
        # record lists (multi-GB of Python objects for 500K+ file libraries).
        ran_at = datetime.now().isoformat()
        _enter_phase("post", "Computing changes vs previous scan...")
        # Shovel credit for this interval, counted off the same signature map
        # (see count_pile_resolved). Stays 0 if there is no previous scan to
        # compare against, or if this block fails — never a guess.
        ns_resolved = 0
        # Read once, here: the dead-registration half of the shovel count needs
        # the previous scan's hash set, and the progress pass below needs the
        # same record to latch against.
        _ns_prev = db_get_meta('ns_progress')
        # This scan's dead registrations, read by the shovel count and the
        # progress pass both; worked out once (SCAN SC11).
        dead_regs = None
        diff = None
        try:
            # One tree's previous signatures at a time: each map is a string
            # per file of the last scan, held beside this scan's records. The
            # torrent tree goes first because the shovel count reads it too;
            # the entries are still listed library first, as they always were.
            prev_torrents = db_load_file_signatures('torrents')
            dead_regs = dead_registration_hashes(torrent_files_data)
            ns_resolved = count_pile_resolved(
                prev_torrents, torrent_files_data,
                prev_dead_regs=(_ns_prev or {}).get('last_dead_regs'), dead_regs=dead_regs)
            had_torrents = bool(prev_torrents)
            new_media = {'linked': 0, 'copies': 0, 'unseeded': 0, 'moved': 0}
            torrent_root = _norm_abs(cfg.get('LOCAL_PATH', '')) if cfg.get('LOCAL_PATH') else None
            diff_torrents = None
            # The torrent files linked since the last scan, which the library's
            # diff reads to tell a new link from a moved one. With no previous
            # torrent scan it can't tell, and every link counts as new.
            newly_linked = set() if had_torrents else None
            if had_torrents:
                diff_torrents = compute_diff_from_signatures(
                    {'torrents': prev_torrents},
                    {"torrent_files": torrent_files_data, "dashboard": dashboard_stats},
                    newly_linked=newly_linked)
            prev_torrents = None
            prev_media = db_load_file_signatures('media')
            had_media = bool(prev_media)
            if had_media or had_torrents:
                prev_score = (db_load_results().get('dashboard') or {}).get('score')
                diff_media = compute_diff_from_signatures(
                    {'media': prev_media},
                    {"media_files": media_files_data, "dashboard": dashboard_stats},
                    prev_score=prev_score, new_media=new_media, torrent_root=torrent_root,
                    # Read only if the library both gained and lost a path.
                    prev_library_keys=db_load_library_keys, newly_linked=newly_linked)
                prev_media = None
                if not had_torrents:
                    diff_torrents = compute_diff_from_signatures(
                        {'torrents': {}},
                        {"torrent_files": torrent_files_data, "dashboard": dashboard_stats})
                diff = _merge_tab_diffs(diff_media, diff_torrents, prev_score, dashboard_stats)
                # The New in the library card's series rides the upload snapshot,
                # so the dashboard's range applies to it like every other series.
                # Only a scan that compared its library against a previous one
                # counts, so a gap reads as "not counted", never as zero.
                if upload_snapshot is not None and had_media:
                    upload_snapshot.setdefault('_library', {})['new_media'] = new_media
            else:
                log.info("No previous file signatures stored — change log skipped this run, "
                         "resumes on the next audit.")
        except Exception as e:
            log.warning(f"Could not compute the change log entry: {e}")
        # Advance the Next steps reward counters (cumulative shovel count,
        # hardlink high-water mark, clean-state streaks). Computed here and
        # written in the publish, so /api/next_steps never recomputes history —
        # it is polled, and this is a single small app_meta row.
        # NB: `update_progress` is also a state.py import, hence the namespace.
        _ns_next = None
        try:
            _ns_det  = dashboard_stats['current']['details']
            # Built with the *previous* progress so prior latches still apply;
            # update_progress then unions in whatever was newly earned. This is
            # what makes the prize layer ratchet — points accrue for action and
            # nothing is ever deducted for inaction or regression.
            _ns_runs  = db_get_recent_runs(limit=2000)
            # Prune deleted titles before it was on Rounds, and its own record
            # says which: counted once, here or at the next delete, whichever
            # comes first (rounds.seed_prune, PRUNE P22). Only on a progress
            # record that exists, since a seeded empty one would read as an
            # install that predates the achievement timeline.
            if _ns_prev and 'pruned' not in _ns_prev:
                _ns_prev = rounds.seed_prune(_ns_prev, db_get_meta(prune.HISTORY_KEY) or [])
            _ns_state = rounds.build_state(
                cfg, result, _ns_runs, progress=_ns_prev)
            # `runs` is read once ever, on the audit that first writes a
            # `history`: an install that predates the achievement timeline gets
            # everything the audit log can prove dated retroactively. See
            # rounds.history_from_runs.
            _ns_next = rounds.update_progress(
                _ns_prev, cfg, _ns_det, state=_ns_state, resolved=ns_resolved,
                dead_regs=(dead_regs if dead_regs is not None
                           else dead_registration_hashes(torrent_files_data)),
                runs=_ns_runs)
        except Exception as e:
            log.warning(f"Could not compute Next steps progress: {e}")
        # This scan's view of the client and the disk is now the one every stored
        # figure is built from, so it becomes what the next scan is measured
        # against — advanced **only** on a scan that persisted, so a refused
        # collapse never becomes the next scan's baseline. That alone did
        # nothing about two *accepted* 40% declines, each of which passed against
        # the scan before it (100 → 60 → 36). This comment used to claim it did;
        # the 2026-09-10 outside review's S02 showed otherwise. The reference is
        # what catches instalments — the largest counts persisted in the last
        # `_GUARD_REFERENCE_DAYS` days — and a manual scan that accepted a change
        # restarts it from itself (decisions 1 and 2 (a), 2026-09-15).
        counts = {
            'torrent_count': source_report.get('torrent_count', 0),
            'file_map_size': source_report.get('file_map_size', 0),
            'torrent_files': filesystem['torrents'].get('files', 0),
            'media_files':   filesystem['media'].get('files', 0),
        }

        # ── Compress, then publish (S04, decisions 1/2/4 — 2026-09-15) ────────
        # Everything above is computed; nothing above this line has been stored.
        # The seven blobs are built **outside** the transaction because
        # compression is the expensive half and the write is the cheap one
        # (measured: 21 s against 0.1 s per tab at 650,000 files — see
        # db.PreparedFileResults), so the write lock is held for a fraction of a
        # second even on the largest library. The previous generation is never
        # read, here or anywhere in a scan, so this holds no second inventory:
        # the extra peak is the compressed blobs alone, 46 MB measured at that size
        # against a record list already costing several GB.
        _enter_phase("post", "Saving file results...")
        # The Triage subset once: its own row, and the library map's dead seeds.
        triage_set = [f for f in torrent_files_data if _is_triage_relevant(f)]
        # The library map's row, which the exclusion suggestions read too: its
        # folders' sums, and the disc rips it passed on the way.
        discs = {}
        map_row = library_map_row(media_files_data, torrent_files_data,
                                  dead=dead_seed_keys(triage_set), discs=discs)
        suggestions = exclusion_suggestions(cfg, torrent_folders, map_row, discs)
        del torrent_folders, discs
        staged = [
            ('media',    db_prepare_file_results(media_files_data)),
            ('torrents', db_prepare_file_results(torrent_files_data)),
            # Compact Triage working set (references, not copies) — lets the
            # Triage page skip deserializing the full torrent list.
            ('triage',   db_prepare_file_results(triage_set)),
            # Compact Cleanup working set, after the orphan stamps (C10): the
            # page and the delete script read this, never the full torrent list.
            # Orphans, then the leftover links riding their carriers (C17).
            ('cleanup',  db_prepare_file_results(cleanup_working_set(torrent_files_data))),
            # The folders beside it (C26, C27), written every scan so a clean
            # one replaces the last list. Paths, so never in the details.
            ('cleanup_folders', db_prepare_file_results(
                [{'kind': 'unchecked', 'path': p}
                 for p in unchecked_folders[:CLEANUP_FOLDERS_MAX]]
                + [{'kind': 'empty', **f} for f in empty_folders[:CLEANUP_FOLDERS_MAX]])),
            # Compact Dedupe working set (R6, Phase 14): the page and the script
            # read this, never both full lists. References, keyed by tree.
            ('dedupe',   db_prepare_file_results(
                dedupe_lists)),
            # The dashboard's library map: per-title byte sums by state, both
            # trees. Names, so its own row, served by /api/library_map.
            ('library_map', db_prepare_file_results(map_row)),
            # Settings' exclusion suggestions, written every scan so one that
            # no longer applies goes. Folder names, so never in the details.
            ('exclusion_suggestions', db_prepare_file_results(suggestions)),
            # Prune's units and groups (PRUNE). Written every scan, a stub when
            # Prune is off, so a row from when it was on never outlives it.
            ('prune', db_prepare_file_results(prune_row)),
        ]
        del prune_row
        del map_row, suggestions
        staged_sigs = [
            ('media',    db_prepare_file_signatures(file_signatures(media_files_data))),
            ('torrents', db_prepare_file_signatures(file_signatures(torrent_files_data))),
        ]
        # The next scan's way to tell a moved library file from a new one,
        # kept by the assemble.
        staged_keys = unlinked_keys
        del unlinked_keys
        _enter_phase("post", "Saving audit results...")
        # One transaction. Every piece of this scan lands, or none does — so a
        # reader can never join two generations and an interruption leaves the
        # last complete scan whole (S04). `ran_at` names the generation; each
        # file_results stats row carries it, which is what lets the probe say
        # whether every stored piece came from one scan.
        try:
            with db_publish() as pub:
                # Before the snapshot: the yield summary below reads the stored
                # series through these, and so does every later range.
                db_set_meta('tracker_aliases', tracker_aliases, conn=pub)
                if upload_snapshot is not None:
                    db_save_upload_snapshot(upload_snapshot,
                                            source=cfg.get('TORRENT_SOURCE', 'qbit'), conn=pub)
                # Read back through the same transaction, so the summary still
                # includes this scan's own snapshot exactly as it did when the
                # snapshot was committed before this was computed.
                try:
                    result["yield_summary"] = _build_yield_summary(conn=pub)
                except Exception as e:
                    log.warning(f"Could not compute yield summary: {e}")
                    result["yield_summary"] = None
                if diff:
                    db_save_change_log_entry(
                        ran_at=ran_at,
                        health_score=dashboard_stats['score'],
                        trigger=trigger,
                        source=cfg.get('TORRENT_SOURCE', 'qbit'),
                        diff=diff,
                        conn=pub,
                    )
                for tab, prepared in staged:
                    db_save_file_results(tab, prepared, conn=pub, generation=ran_at)
                for tab, prepared in staged_sigs:
                    db_save_file_signatures(tab, prepared, conn=pub)
                db_save_library_keys(staged_keys, conn=pub)
                # Prune's per-torrent upload point, at most one a day (P7).
                db_apply_upload_point(upload_plan, conn=pub)
                for hist in staged_history:
                    db_save_history(hist, conn=pub)
                db_save_results(result, conn=pub)
                # Snapshot stores only dashboard stats — no file lists
                # (eliminates 300MB+ per row)
                db_save_audit(trigger, dashboard_stats['score'], 'ok', None,
                              {"dashboard": dashboard_stats},
                              source=cfg.get('TORRENT_SOURCE', 'qbit'),
                              duration_seconds=round(time.time() - scan_start, 1),
                              ran_at=ran_at, peak_rss_mb=_scan_peak_rss(), conn=pub)
                if _ns_next is not None:
                    # A read-modify-write on the publish's own connection,
                    # merging the event counters as they stand *now*: `_ns_prev`
                    # was read at the top of this phase, and a trump or backfill
                    # credited since then would otherwise be erased by this
                    # write. `db_publish` holds `_meta_lock`, so a credit landing
                    # mid-publish waits and merges rather than being lost.
                    # See rounds.merge_event_counters.
                    db_update_meta('ns_progress',
                                   lambda latest: rounds.merge_event_counters(_ns_next, latest),
                                   conn=pub)
                db_set_meta('source_baseline', {
                    'at': ran_at, 'source': source_report.get('source'), **counts}, conn=pub)
                db_set_meta('source_reference', advance_reference(
                    reference_points, counts, reset=any(accepted)), conn=pub)
                db_set_meta('last_source_report', source_report, conn=pub)
                db_set_meta('audit_generation', {
                    'id': ran_at, 'trigger': trigger,
                    # When it began: what it can't have seen came after this
                    # (Prune hides a title deleted since, PRUNE P19).
                    'started': datetime.fromtimestamp(scan_start).isoformat(),
                    'media': len(media_files_data), 'torrents': len(torrent_files_data)},
                    conn=pub)
                if not source_report.get('partial'):
                    db_delete_meta('last_source_anomaly', conn=pub)
                # Scan finished — clear the crash-loop streak so future startups
                # scan normally.
                db_set_meta('consecutive_aborted_scans', 0, conn=pub)
        except Exception as e:
            raise _PublishFailed(str(e)) from e
        finally:
            del staged, staged_sigs, staged_keys
        rss = process_rss_mb()
        log.info(f"Audit complete: {len(torrent_files_data)} torrent file(s), "
                 f"{len(media_files_data)} media file(s), {len(trackers)} tracker(s), "
                 f"{round(time.time() - scan_start)}s"
                 + (f", rss={rss} MB" if rss is not None else ""))
        if stat_errors:
            log.warning(f"Audit complete with {stat_errors} unreadable file(s) — check earlier warnings.")
        # Folders deeper than a release folder that could not be listed: counted
        # and shown, not refused (S03 refuses only near the root).
        unlistable = sum(block.get('unlistable', 0) for block in filesystem.values())
        if unlistable:
            log.warning("Audit complete with %d folder(s) that could not be listed — "
                        "check earlier warnings.", unlistable)
        problems = ([f"{stat_errors} file(s) could not be read"] if stat_errors else []) + \
                   ([f"{unlistable} folder(s) could not be listed"] if unlistable else [])
        status_msg = (f"Audit complete. {' and '.join(problems)} — check logs." if problems
                      else "Audit complete.")
        set_state(status_message=status_msg, last_scan_status="ok")
    except _SourceAnomaly as e:
        # Not an error path: the scan ran, decided its own inputs were not
        # trustworthy, and declined to overwrite good data with them. Nothing is
        # written except the reason — see `_record_source_anomaly`.
        _record_source_anomaly(e.anomaly, trigger, cfg, scan_start,
                               persist=persist_source_errors)
    except _PublishFailed as e:
        # The transaction rolled back, so the last scan that completed is still
        # whole — file lists, signatures, upload snapshots and change log all
        # from one generation. Reported as an error run, on a fresh connection,
        # because the publish's own connection is gone.
        msg = (f"Audit error: the scan finished but could not be saved ({e}). Nothing from "
               f"this scan was stored — the file lists, health score and change log still "
               f"describe the last scan that completed. Check that the data volume is "
               f"writable and has free space, then scan again.")
        log.error(msg)
        try:
            _save_error_status(msg)
            db_save_audit(trigger, None, 'error', msg, {},
                          source=cfg.get('TORRENT_SOURCE', 'qbit'),
                          duration_seconds=round(time.time() - scan_start, 1),
                          peak_rss_mb=_scan_peak_rss())
            # The process declined to write, it did not die — same reading as a
            # refused scan (CLEANUP §8). Leaving the streak standing would let a
            # run of failed publishes trip the crash-loop breaker and stop
            # automatic scanning altogether.
            db_set_meta('consecutive_aborted_scans', 0)
        except Exception as e2:
            log.error(f"Could not persist the failed-publish status: {e2}")
        set_state(status_message=msg, last_scan_status="error")
    except sources.SourceConnectionError as e:
        msg = str(e)
        log.error(msg)
        if persist_source_errors:
            _save_error_status(msg)
            db_save_audit(trigger, None, 'error', msg, {}, source=cfg.get('TORRENT_SOURCE', 'qbit'), duration_seconds=round(time.time() - scan_start, 1), peak_rss_mb=_scan_peak_rss())
        set_state(status_message=msg, last_scan_status="error")
    except MemoryError:
        # Python-level allocation failure (the kernel OOM killer SIGKILLs instead —
        # that case is handled by the scan marker at next boot). Drop the big scan
        # structures first so this error path itself has memory to log and persist.
        try:
            del inode_map
        except NameError:
            pass
        try:
            del qbit_file_map
        except NameError:
            pass
        try:
            del duplicate_map
        except NameError:
            pass
        try:
            del torrent_files_data
        except NameError:
            pass
        try:
            del media_files_data
        except NameError:
            pass
        gc.collect()
        rss = process_rss_mb()
        msg = ("Audit error: out of memory (MemoryError)"
               + (f" at ~{rss} MB RSS" if rss is not None else "")
               + ". The scan exceeded available memory — raise the container memory limit "
                 "or exclude large structural directories (e.g. disc folders). "
                 "See /api/debug/report.")
        log.error(msg)
        try:
            _save_error_status(msg)
            db_save_audit(trigger, None, 'error', msg, {}, source=cfg.get('TORRENT_SOURCE', 'qbit'),
                          duration_seconds=round(time.time() - scan_start, 1),
                          peak_rss_mb=_scan_peak_rss())
        except Exception as e2:
            log.error(f"Could not persist out-of-memory error status: {e2}")
        set_state(status_message=msg, last_scan_status="error")
    except Exception as e:
        msg = f"Audit error: {e}"
        log.exception("Unexpected error during audit")
        _save_error_status(msg)
        db_save_audit(trigger, None, 'error', msg, {}, source=cfg.get('TORRENT_SOURCE', 'qbit'), duration_seconds=round(time.time() - scan_start, 1), peak_rss_mb=_scan_peak_rss())
        set_state(status_message=msg, last_scan_status="error")
    finally:
        sampler_stop.set()
        # Persist this scan's phase history (with per-phase RSS) so the debug
        # report can show it even after a process restart.
        try:
            db_set_meta('last_scan_phases', get_state().get('phase_history') or [])
        except Exception:
            pass
        # The process survived to this point — remove the crash marker. If the
        # process is killed mid-scan (OOM), this never runs and the marker is
        # found at next startup, which records an 'aborted' audit run.
        try:
            db_delete_meta('scan_marker')
        except Exception:
            pass
        # Drop any scan structures this frame still references (assignment is
        # NameError-proof across the success and error paths), then hand the
        # freed pages back to the OS — glibc otherwise keeps the scan's peak
        # resident for the container's lifetime, which on very large libraries
        # ratchets RSS upward until the next restart.
        qbit_file_map = inode_map = duplicate_map = None
        torrent_key_order = media_key_order = None
        torrent_files_data = media_files_data = None
        result = not_imported_paths = None
        # SCAN SC3. The process's own thresholds come back here, whichever way
        # the scan ended, and only here: after the names above are dropped and
        # straight before the collection below. Put back any earlier, the full
        # pass the scan held off would run at the next young collection, over
        # structures that are still alive.
        gc.set_threshold(*gc_thresholds)
        try:
            rss_before = process_rss_mb()
            gc.collect()
            if malloc_trim() and rss_before is not None:
                log.info(f"Post-scan memory trim: rss {rss_before} -> {process_rss_mb()} MB")
        except Exception:
            pass
        scan_end = time.time()
        set_state(progress=100, is_scanning=False,
                  last_audit_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                  trigger="idle", phase="idle",
                  last_scan_completed_at=scan_end,
                  last_scan_duration=scan_end - scan_start)
