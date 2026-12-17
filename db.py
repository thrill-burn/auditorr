import os
import json
import zlib
import itertools
import sqlite3
from array import array
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

log = logging.getLogger(__name__)

DATA_DIR = os.environ.get('DATA_DIR', '/app/data')
DB_FILE  = os.path.join(DATA_DIR, 'auditorr.db')

# How long a connection waits for the write lock before raising
# `sqlite3.OperationalError: database is locked`. Python's `sqlite3.connect`
# default is **5 seconds** (its documented `timeout` parameter), which is what
# applied here until Phase 13 — no value was passed at all.
#
# It is raised deliberately, as part of S04's one-transaction publish: a scan
# now takes the write lock for the whole of its publish, so a config save or a
# `db_update_meta` credit landing in that window waits instead of failing.
# Measured 2026-09-15 on this code path: staging the compression outside the
# transaction (the user's decision, below) leaves the lock held for the writes
# alone — 0.00 s at 8,000 files, 0.10 s at 650,000. Sixty seconds is ~100× the
# worst measured hold, so a writer that still times out is a real problem
# rather than ordinary contention. **A lost `ns_progress` credit is permanent**
# (Rounds' first rule is that points are never taken away), which is why the
# number errs long rather than short.
DB_BUSY_TIMEOUT = float(os.environ.get('AUDITORR_DB_TIMEOUT', '60'))

DEFAULT_CONFIG = {
    'TORRENT_SOURCE':     'qbit',   # 'qbit' | 'qui'
    'QB_HOST':            '',
    'QB_USER':            '',
    'QB_PASS':            '',
    'QUI_HOST':           '',
    'QUI_API_KEY':        '',
    # Browser-facing link addresses, for setups reached through a reverse proxy.
    # Blank means "same as the host above" — see link_base() in arr.py. These are
    # never fetched by the server; the *_HOST keys stay the API address so that an
    # auth proxy in front of the UI can't break scanning.
    'QB_EXTERNAL_URL':    '',
    'QUI_EXTERNAL_URL':   '',
    'ALLOW_CLIENT_DELETE': False,  # Workflows may delete torrents+files via the client (opt-in)
    'MEDIA_PATH':         '/data/media',
    'REMOTE_PATH':        '/data/torrents',
    'LOCAL_PATH':         '/data/torrents',
    'WATCHDOG_ENABLED':   True,
    'WATCHDOG_COOLDOWN':  60,
    'SCHEDULED_INTERVAL': 360,
    'OR_RATIO':           0.01,
    'NI_RATIO':           0.01,
    'DUP_RATIO':          0.01,
    # Relative importance of each score component. Normalized to 100 points at
    # scoring time, so any non-negative numbers are valid — the defaults happen
    # to sum to 100 already, which keeps them readable as point values.
    'WEIGHT_HARDLINKED':  70,
    'WEIGHT_ORPHANED':    10,
    'WEIGHT_NOT_IMPORTED': 10,
    'WEIGHT_DUPLICATES':  10,
    'EXCLUSION_PATTERNS':          [],
    'DISC_RIP_EXCLUSION_PRESETS':  [],
    'MEDIA_SERVER_EXCLUSION_PRESETS': [],
    'EXCLUSION_HIDE_FROM_EXPLORER': False,
    # Exclusion suggestions the user said "Not this" to, by id
    # (`audit.exclusion_suggestions`), so they don't come back.
    'EXCLUSION_SUGGESTIONS_DISMISSED': [],
    'SONARR_URL':         '',
    'SONARR_API_KEY':     '',
    'RADARR_URL':         '',
    'RADARR_API_KEY':     '',
    'SONARR_EXTERNAL_URL': '',  # Browser-facing link address; blank = SONARR_URL
    'RADARR_EXTERNAL_URL': '',  # Browser-facing link address; blank = RADARR_URL
    'SONARR_REMOTE_PATH': '',  # Path as Sonarr sees it (inside its container)
    'RADARR_REMOTE_PATH': '',  # Path as Radarr sees it (inside its container)
    'ARR_CONNECTIONS':    [],  # Optional multi-instance Sonarr/Radarr connections
    'ACQUIRE_DOWNLOAD_FROM': [],  # Indexer names to download from (Workflows)
    'ACQUIRE_SEEDING_ON':    [],  # Indexer names the file must also be on (Workflows)
    # Prune (prompts/active/PRUNE.md). Plex is what turns it on: without a
    # media server every title's watch history is unknown, and an unknown is
    # never offered for deletion (P1).
    'PLEX_URL':           '',
    'PLEX_TOKEN':         '',
    'PLEX_PATH':          '',   # The library's path as Plex sees it (inside its container)
    'PLEX_LOCAL_PATH':    '',   # The same folder as auditorr sees it; blank = MEDIA_PATH
    'TAUTULLI_URL':       '',   # Optional: every play, with completion; else Plex's history
    'TAUTULLI_API_KEY':   '',
    # Plex account ids whose plays count; None = everyone (nobody picked yet).
    'PRUNE_WATCH_USERS':  None,
    # {tracker: {'min_seed_days': n}}: a tracker's hit-and-run minimum (a unit
    # is protected until every torrent on it has seeded that long). Whose upload
    # counts is picked on the Prune page, day to day (PRUNE P13).
    'PRUNE_TRACKER_RULES': {},
    'PRUNE_KEEP_LABEL':   'keep',  # A Plex label that keeps a title off the list
    'PRUNE_KEEP_TAG':     'keep',  # A Sonarr/Radarr tag that does the same
    # Lets Prune have Sonarr and Radarr delete library files (PRUNE P19). Off, it
    # only lists. The torrents' half is ALLOW_CLIENT_DELETE, as everywhere.
    'ALLOW_LIBRARY_DELETE': False,
}

# Ordered to match the four dashboard cards (and the config donut's segments).
SCORE_WEIGHT_KEYS = ('WEIGHT_HARDLINKED', 'WEIGHT_ORPHANED',
                     'WEIGHT_NOT_IMPORTED', 'WEIGHT_DUPLICATES')

# The browser-facing link addresses, paired with the API address each falls back
# to when blank. Order is the order they appear in the Config UI.
EXTERNAL_URL_KEYS = (
    ('QB_EXTERNAL_URL',     'QB_HOST',     'qBittorrent External URL'),
    ('QUI_EXTERNAL_URL',    'QUI_HOST',    'qui External URL'),
    ('SONARR_EXTERNAL_URL', 'SONARR_URL',  'Sonarr External URL'),
    ('RADARR_EXTERNAL_URL', 'RADARR_URL',  'Radarr External URL'),
)

# Prune's media-server addresses. New keys, so a bad one is an error on save
# (url_problem's rule for keys nothing is stored in yet).
MEDIA_SERVER_URL_KEYS = (
    ('PLEX_URL',     'Plex URL'),
    ('TAUTULLI_URL', 'Tautulli URL'),
)
PRUNE_WATCH_USERS_MAX = 200
PRUNE_TRACKER_RULES_MAX = 200
PRUNE_MIN_SEED_DAYS_MAX = 3650
PRUNE_LABEL_MAX_CHARS = 100

# The API addresses. Checked on save too, but only as a warning — see
# url_problem() for why an existing install must never be locked out of Config.
API_URL_KEYS = (
    ('QB_HOST',    'qBittorrent Host URL'),
    ('QUI_HOST',   'qui Host URL'),
    ('SONARR_URL', 'Sonarr URL'),
    ('RADARR_URL', 'Radarr URL'),
)


def url_problem(label, value, max_len=300):
    """Describe what's wrong with a configured URL, or None if it's usable.

    http/https only. An API address with any other scheme can't be fetched, and
    a *link* address with one (javascript:, data:) would execute in the page
    instead of navigating. A missing scheme is rejected as well: "media.example
    .com" renders as a *relative* link into auditorr, so it fails silently and
    looks like the feature is broken rather than the value.

    Callers decide the severity. New keys treat this as an error — nothing is
    stored there yet, so no install can be locked out. The pre-existing API keys
    treat it as a warning: an install that has held an unschemed URL for months
    must still be able to save unrelated settings.
    """
    text = str(value or '').strip()
    if not text:
        return None
    if len(text) > max_len:
        return f"{label} is too long"
    if not text.lower().startswith(('http://', 'https://')):
        return f"{label} must start with http:// or https://"
    return None


def score_weight_points(cfg):
    """Resolve the four score weights into points that sum to 100.

    Weights are relative: only their ratio matters, so users can type whatever
    numbers express their priorities and never see an invalid total. A category
    weighted 0 earns 0 points and is reported as unscored rather than failed.
    """
    raw = []
    for key in SCORE_WEIGHT_KEYS:
        try:
            val = float(cfg.get(key, DEFAULT_CONFIG[key]))
        except (ValueError, TypeError):
            val = float(DEFAULT_CONFIG[key])
        raw.append(max(0.0, val))
    total = sum(raw)
    if total <= 0:
        # Guarded at save time, but config can also arrive from an older DB row
        # or a hand-edited file — fall back rather than divide by zero.
        raw   = [float(DEFAULT_CONFIG[k]) for k in SCORE_WEIGHT_KEYS]
        total = sum(raw)
    return {key: (val / total) * 100 for key, val in zip(SCORE_WEIGHT_KEYS, raw)}


def _db_conn():
    conn = sqlite3.connect(DB_FILE, timeout=DB_BUSY_TIMEOUT)
    conn.row_factory = sqlite3.Row
    # WAL mode allows concurrent reads during writes — better for Flask threads
    # reading results while the audit thread writes them.
    conn.execute("PRAGMA journal_mode=WAL")
    # Enforce declared foreign key constraints (SQLite ignores them by default).
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# ---------------------------------------------------------------------------
# One generation, published and read as one (S04)
# ---------------------------------------------------------------------------
#
# Every save function below used to open its own connection and commit its own
# write, so one audit published in sixteen independently committed pieces. Two
# things followed, and the 2026-09-10 outside review's S04 is both of them:
#
#  * a reader of two rows could combine two scans — the brief's probe read media
#    generation 2 against torrents generation 1, and the resulting join read one
#    file as unseeded (Backfill offers a grab) and one as not imported (Triage
#    offers a delete);
#  * a publish interrupted part-way *persisted* the mix, signatures included, so
#    the next scan's diff spanned two generations.
#
# The fix is one transaction for the write side (`db_publish`) and one read
# transaction for the read side (`db_read_snapshot`). Both halves are needed:
# `db_load_file_results` opens its own connection per call, so even an atomic
# publish leaves two reads as two snapshots.
#
# Every save/load below therefore takes `conn=None`. **A caller-supplied
# connection is neither committed nor closed here** — it belongs to whoever
# opened the transaction.


@contextmanager
def _writing(conn):
    """The write half of the `conn=None` contract."""
    if conn is not None:
        yield conn
        return
    own = _db_conn()
    try:
        yield own
        own.commit()
    finally:
        own.close()


@contextmanager
def _reading(conn):
    """The read half of the `conn=None` contract."""
    if conn is not None:
        yield conn
        return
    own = _db_conn()
    try:
        yield own
    finally:
        own.close()


@contextmanager
def db_publish():
    """One connection, one transaction: a scan's results land whole or not at all.

    `BEGIN IMMEDIATE` takes the write lock up front rather than on the first
    write, so the publish either starts or waits — it never gets half-way and
    then discovers the lock is gone. In WAL a reader is never blocked by this
    and sees either the whole previous generation or the whole new one
    (sqlite.org/isolation.html: *"when a read transaction starts, that reader
    continues to see an unchanging snapshot of the database file as it existed
    at the moment in time when the read transaction started"*).

    **`_meta_lock` is taken before the transaction, not inside it**, and that
    ordering is load-bearing. `db_update_meta` holds `_meta_lock` across its own
    read-modify-write; if the publish took the SQLite write lock first and then
    waited for `_meta_lock`, the two would deadlock until the busy timeout —
    and worse, a `db_update_meta` that read *before* the publish and wrote
    *after* it would silently erase the publish's `ns_progress`. Taking the
    Python lock first makes every writer of that row queue in one order, so a
    trump or backfill credit landing mid-publish waits and then merges.

    Anything raised inside rolls the whole thing back, which is what makes an
    interrupted publish leave the previous generation whole.
    """
    with _meta_lock:
        conn = _db_conn()
        try:
            conn.execute('BEGIN IMMEDIATE')
            yield conn
            conn.commit()
        except BaseException:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()


@contextmanager
def db_read_snapshot():
    """One connection with a read transaction open — every read sees one generation.

    For the readers that read more than one row and join them: Dedupe (both
    endpoints), the config-save health recompute (which writes a dashboard back,
    so a mixed read *persists* a wrong health score), Cleanup and Triage.

    `BEGIN` is issued explicitly because python's `sqlite3` will not: with the
    legacy `isolation_level=""` a transaction is opened implicitly before
    INSERT/UPDATE/DELETE/REPLACE and **not** before SELECT, so a bare run of
    SELECTs on one connection is still one snapshot per statement. Deferred, so
    the snapshot is taken by the first read rather than at open.

    **Pinning is a transaction, not a copy.** Nothing here materialises a second
    inventory; the reads that follow are the same reads, on one connection.
    """
    conn = _db_conn()
    try:
        conn.execute('BEGIN')
        yield conn
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()


class PreparedFileResults:
    """A compressed `file_results` blob, ready to be written.

    Compression is the expensive half of a file-list write and the cheap half is
    the write. Measured 2026-09-15 on this exact code path (zlib level 1):

        8,000 files    compress 0.27 s   blob 0.2 MB    write+commit 0.00 s
        100,000 files  compress 2.54 s   blob 2.8 MB    write+commit 0.01 s
        650,000 files  compress 21.3 s   blob 18.1 MB   write+commit 0.10 s

    So compressing *inside* the publish transaction would hold the write lock
    for about a minute on a large library, while staging the blobs first holds
    it for a fraction of a second. The user chose staging (decision 4,
    2026-09-15): the extra peak is the compressed blobs alone — measured 46 MB
    for both file lists and both signature maps at 650,000 files, plus the two
    compact rows, against a record list already costing several GB — and **the
    previous generation is still never read**, which is what
    "never hold two inventories" is actually protecting.

    Those compress times are the pure-Python encoder's. Since SCAN SC1
    (2026-11-15) the whole save step is about 2 s at 650,000 files, still 20
    times the write, so staging stands.
    """

    __slots__ = ('count', 'blob')

    def __init__(self, count, blob):
        self.count = count
        self.blob  = blob


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = _db_conn()
    try:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS audit_runs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                ran_at        TEXT    NOT NULL,
                trigger       TEXT    NOT NULL,
                health_score  REAL,
                status        TEXT    NOT NULL DEFAULT 'ok',
                error_message TEXT
            );
            CREATE TABLE IF NOT EXISTS audit_snapshots (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                audit_run_id  INTEGER NOT NULL REFERENCES audit_runs(id),
                snapshot_json TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_runs_ran_at ON audit_runs(ran_at);
            CREATE TABLE IF NOT EXISTS latest_results (
                id           INTEGER PRIMARY KEY CHECK (id = 1),
                results_json TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS history (
                id           INTEGER PRIMARY KEY CHECK (id = 1),
                hourly_stats TEXT    NOT NULL DEFAULT '[]',
                daily_stats  TEXT    NOT NULL DEFAULT '[]'
            );
            CREATE TABLE IF NOT EXISTS config (
                id          INTEGER PRIMARY KEY CHECK (id = 1),
                config_json TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS upload_snapshots (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                taken_at    TEXT    NOT NULL,
                snapshot    TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_upload_taken_at ON upload_snapshots(taken_at);
            CREATE TABLE IF NOT EXISTS change_log (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                ran_at       TEXT NOT NULL,
                health_score REAL,
                trigger      TEXT,
                source       TEXT NOT NULL DEFAULT 'qbit',
                diff_json    TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_change_log_ran_at ON change_log(ran_at);
            CREATE TABLE IF NOT EXISTS file_results (
                tab        TEXT PRIMARY KEY,
                files_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS app_meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            -- Prune's per-torrent upload history (PRUNE P7): one row per kept
            -- day, a compressed map of registration → all-time upload holding
            -- only what changed since the row before.
            CREATE TABLE IF NOT EXISTS torrent_upload_points (
                day  TEXT PRIMARY KEY,
                data BLOB NOT NULL
            );
            -- And its one-time baseline (PRUNE P14): each registration's last
            -- activity as the first scan to look read it, written once.
            CREATE TABLE IF NOT EXISTS torrent_upload_baseline (
                id   INTEGER PRIMARY KEY CHECK (id = 1),
                day  TEXT NOT NULL,
                data BLOB NOT NULL
            );
        ''')
        conn.commit()
        # Migrations: add columns that didn't exist in earlier schema versions
        for migration in (
            "ALTER TABLE upload_snapshots ADD COLUMN source TEXT NOT NULL DEFAULT 'qbit'",
            "ALTER TABLE audit_runs ADD COLUMN source TEXT NOT NULL DEFAULT 'qbit'",
            "ALTER TABLE audit_runs ADD COLUMN duration_seconds REAL",
            "ALTER TABLE audit_runs ADD COLUMN peak_rss_mb INTEGER",
        ):
            try:
                conn.execute(migration)
                conn.commit()
            except sqlite3.OperationalError:
                pass  # column already exists
        # Strip full file lists from any existing audit_snapshots rows — they were previously
        # stored there for diff computation but are now handled via file_results + change_log.
        # json_remove operates on the raw SQLite blob without Python deserializing it.
        try:
            conn.execute(
                "UPDATE audit_snapshots SET snapshot_json = "
                "json_remove(snapshot_json, '$.media_files', '$.torrent_files') "
                "WHERE json_type(snapshot_json, '$.media_files') IS NOT NULL "
                "   OR json_type(snapshot_json, '$.torrent_files') IS NOT NULL"
            )
            conn.commit()
        except Exception as e:
            log.warning(f"Could not strip file lists from audit_snapshots: {e}")
    finally:
        conn.close()
    _migrate_json_files()


def _migrate_json_files():
    """Migrate legacy JSON files to SQLite on first run after upgrade from v1.1.

    Safe to call from multiple workers simultaneously: FileNotFoundError on open
    means another worker already completed the migration, so we skip silently.
    All other errors are logged as warnings so real problems remain visible.
    """
    results_file = os.path.join(DATA_DIR, 'results.json')
    history_file = os.path.join(DATA_DIR, 'history.json')
    config_file  = os.path.join(DATA_DIR, 'config.json')

    for filepath, migrate_fn, label in [
        (results_file, lambda d: db_save_results(d),                          'results.json'),
        (history_file, lambda d: db_save_history(d),                          'history.json'),
        (config_file,  lambda d: db_save_config({**DEFAULT_CONFIG, **d}),     'config.json'),
    ]:
        try:
            with open(filepath, 'r') as f:
                data = json.load(f)
            migrate_fn(data)
            try:
                os.remove(filepath)
            except FileNotFoundError:
                pass  # Another worker deleted it first — migration already done
            log.info(f"Migrated {label} to SQLite and removed the file.")
        except FileNotFoundError:
            pass  # File never existed or already migrated — nothing to do
        except Exception as e:
            log.warning(f"Could not migrate {label}: {e}")


# ---------------------------------------------------------------------------
# Audit runs + snapshots
# ---------------------------------------------------------------------------

def db_save_audit(trigger, health_score, status, error_message, snapshot, source='qbit', duration_seconds=None, ran_at=None, peak_rss_mb=None, conn=None):
    if ran_at is None:
        ran_at = datetime.now().isoformat()
    with _writing(conn) as c:
        cur = c.execute(
            'INSERT INTO audit_runs (ran_at, trigger, health_score, status, error_message, source, duration_seconds, peak_rss_mb) VALUES (?,?,?,?,?,?,?,?)',
            (ran_at, trigger, health_score, status, error_message, source, duration_seconds, peak_rss_mb)
        )
        run_id = cur.lastrowid
        c.execute(
            'INSERT INTO audit_snapshots (audit_run_id, snapshot_json) VALUES (?,?)',
            (run_id, json.dumps(snapshot))
        )
        # Keep only last 10 full snapshots to bound disk usage
        c.execute('''
            DELETE FROM audit_snapshots WHERE id NOT IN (
                SELECT id FROM audit_snapshots ORDER BY id DESC LIMIT 10
            )
        ''')
        return run_id


def db_get_last_two_snapshots():
    conn = _db_conn()
    try:
        rows = conn.execute('''
            SELECT s.snapshot_json, r.ran_at, r.id
            FROM audit_snapshots s
            JOIN audit_runs r ON r.id = s.audit_run_id
            WHERE r.status = 'ok'
            ORDER BY r.ran_at DESC LIMIT 2
        ''').fetchall()
        return [{'snapshot': json.loads(r['snapshot_json']), 'ran_at': r['ran_at'], 'id': r['id']} for r in rows]
    finally:
        conn.close()


def db_count_runs_since(since_iso):
    """`{status: count}` of the audit runs at or after `since_iso` — the Last scan
    card's "N scans in the last 30 days", without reading every row."""
    conn = _db_conn()
    try:
        rows = conn.execute(
            'SELECT status, COUNT(*) AS n FROM audit_runs WHERE ran_at >= ? GROUP BY status',
            (since_iso,)
        ).fetchall()
        return {r['status']: r['n'] for r in rows}
    finally:
        conn.close()


def db_get_recent_runs(limit=None):
    conn = _db_conn()
    try:
        if limit is not None:
            rows = conn.execute(
                'SELECT id, ran_at, trigger, health_score, status, error_message, source, duration_seconds, peak_rss_mb FROM audit_runs ORDER BY ran_at DESC LIMIT ?',
                (limit,)
            ).fetchall()
        else:
            rows = conn.execute(
                'SELECT id, ran_at, trigger, health_score, status, error_message, source, duration_seconds, peak_rss_mb FROM audit_runs ORDER BY ran_at DESC'
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def db_clear_audit_history():
    conn = _db_conn()
    try:
        # executescript() issues an implicit COMMIT before running, so no
        # explicit conn.commit() is needed afterwards.
        conn.executescript('DELETE FROM audit_snapshots; DELETE FROM audit_runs;')
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Latest results
# ---------------------------------------------------------------------------

def db_save_results(results, conn=None):
    # Strip file lists — they are stored separately in file_results to keep
    # this row small so every db_load_results call deserializes only summary data.
    summary = {k: v for k, v in results.items() if k not in ('media_files', 'torrent_files')}
    with _writing(conn) as c:
        c.execute(
            'INSERT OR REPLACE INTO latest_results (id, results_json) VALUES (1, ?)',
            (json.dumps(summary),)
        )


def db_load_results(conn=None):
    """The summary row. Through a pinned snapshot the legacy rewrite is skipped.

    The v1.1-era migration below *writes*, and a read pinned by
    `db_read_snapshot` is a read: upgrading it to a write would take the write
    lock from inside what the caller asked for as a snapshot. The migration is
    idempotent and fires only on rows written before v1.2, so the next
    unpinned read performs it; the value returned is identical either way.
    """
    with _reading(conn) as c:
        row = c.execute('SELECT results_json FROM latest_results WHERE id = 1').fetchone()
        if row:
            data = json.loads(row['results_json'])
            # Migrate any file lists present in old-format rows into file_results,
            # then rewrite the row without them so future reads stay fast.
            needs_rewrite = False
            for tab_key, db_tab in [('media_files', 'media'), ('torrent_files', 'torrents')]:
                if tab_key in data:
                    files = data.pop(tab_key)
                    needs_rewrite = True
                    if conn is not None:
                        continue
                    existing = c.execute(
                        'SELECT 1 FROM file_results WHERE tab = ?', (db_tab,)
                    ).fetchone()
                    if not existing:
                        compressed = zlib.compress(json.dumps(files).encode(), level=1)
                        c.execute(
                            'INSERT INTO file_results (tab, files_json) VALUES (?, ?)',
                            (db_tab, compressed)
                        )
            if needs_rewrite and conn is None:
                c.execute(
                    'UPDATE latest_results SET results_json = ? WHERE id = 1',
                    (json.dumps(data),)
                )
                c.commit()
            return data
        return {"trackers": [], "status": "No audit run yet.", "dashboard": None}


# Items per `json.dumps` call when a file list is staged: about a megabyte of
# text for file records, so the encoder's output is never the whole list.
_JSON_BATCH = 2000
# The value types `_json_chunks` streams rather than hands to the encoder whole.
_JSON_NESTED = frozenset((list, tuple, dict))


def _json_chunks(obj):
    """`json.dumps(obj)` as a run of strings, `_JSON_BATCH` items at a time.

    Joined, they are exactly the text `json.JSONEncoder().iterencode(obj)`
    yields: a list is its items' encodings joined by `, ` inside brackets, a
    dict its `key: value` pairs joined the same way inside braces, and each
    batch is encoded by `json.dumps` with the brackets or braces cut off.

    Which values are streamed and which go to the encoder inside a batch only
    changes where the text is cut, never the text: a list or dict under a
    string key is streamed, anything else (a subclass of one, a value under a
    key `json` would have to coerce) is left to `json.dumps`.
    """
    if isinstance(obj, (list, tuple)):
        if not obj:
            yield '[]'
            return
        for i in range(0, len(obj), _JSON_BATCH):
            yield ('[' if i == 0 else ', ') + json.dumps(obj[i:i + _JSON_BATCH])[1:-1]
        yield ']'
    elif isinstance(obj, dict):
        if not obj:
            yield '{}'
            return
        lead, items = '{', iter(obj.items())
        while True:
            batch = dict(itertools.islice(items, _JSON_BATCH))
            if not batch:
                break
            # A batch holding no list or dict of its own (a signature map is
            # all of them) is one `json.dumps`, with no Python-level loop.
            if _JSON_NESTED.isdisjoint(map(type, batch.values())):
                yield lead + json.dumps(batch)[1:-1]
                lead = ', '
                continue
            # Otherwise each nested value is streamed in its turn, and the
            # values between them are encoded together.
            pending = {}
            for k, v in batch.items():
                if type(k) is str and type(v) in _JSON_NESTED:
                    if pending:
                        yield lead + json.dumps(pending)[1:-1]
                        lead, pending = ', ', {}
                    yield lead + json.dumps(k) + ': '
                    yield from _json_chunks(v)
                    lead = ', '
                else:
                    pending[k] = v
            if pending:
                yield lead + json.dumps(pending)[1:-1]
                lead = ', '
        yield '}'
    else:
        yield json.dumps(obj)


def _compress_json(obj):
    """`zlib.compress(json.dumps(obj).encode(), 1)`, the same bytes, without the
    whole text ever existing: each batch is compressed as it's encoded. A
    `compress` call that returns nothing isn't kept."""
    cobj = zlib.compressobj(level=1)
    chunks = []
    for text in _json_chunks(obj):
        data = cobj.compress(text.encode('utf-8', errors='replace'))
        if data:
            chunks.append(data)
    chunks.append(cobj.flush())
    return b''.join(chunks)


def db_prepare_file_results(files):
    """Compress a file list ready for `db_save_file_results` — outside any lock.

    The JSON goes through zlib a batch at a time (`_json_chunks`), so the whole
    text never exists at once, and each batch is encoded by `json.dumps`, the C
    encoder. `JSONEncoder().iterencode` called directly, which this used, is the
    pure-Python encoder: 68 small strings per torrent record, each compressed
    on its own with nearly every result empty, and the `b''.join` over 20
    million of them was the whole scan's memory peak (SCAN SC1; 7.97 → 0.54 s
    and 1,762 → 21.5 MB on 300,005 records). Empty results are dropped for the
    same reason. The stored bytes are unchanged, held by
    `test_staging_identity.py`.

    Split out from the write in Phase 13 so the publish transaction holds the
    write lock for the write alone — see `PreparedFileResults` for the numbers.

    `files` is a record list, or — for the compact `dedupe` row, which keeps the
    two trees apart — a dict of record lists. `count` is records either way, so
    the stats row means the same thing for every tab.
    """
    count = (sum(len(v) for v in files.values() if isinstance(v, list))
             if isinstance(files, dict) else len(files))
    return PreparedFileResults(count, _compress_json(files))


def db_save_file_results(tab, files, conn=None, generation=None):
    """Store one file-list row. `files` is a list, or an already-compressed blob.

    `generation` stamps the stats row with the publish this belongs to, so a
    reader — or the probe — can say whether every stored piece came from one
    scan (S04). Absent on rows written before Phase 13.
    """
    prepared = files if isinstance(files, PreparedFileResults) else db_prepare_file_results(files)
    with _writing(conn) as c:
        c.execute(
            'INSERT OR REPLACE INTO file_results (tab, files_json) VALUES (?, ?)',
            (tab, prepared.blob)
        )
        # Cheap stats so other code paths (config-save recompute guard, debug
        # report) can learn the library size without deserializing the blob.
        stats = {
            'count':            prepared.count,
            'compressed_bytes': len(prepared.blob),
            'saved_at':         datetime.now().isoformat(),
        }
        if generation is not None:
            stats['generation'] = generation
        c.execute(
            'INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)',
            (f'file_results_{tab}_stats', json.dumps(stats))
        )


def db_load_file_results(tab, conn=None):
    with _reading(conn) as c:
        row = c.execute('SELECT files_json FROM file_results WHERE tab = ?', (tab,)).fetchone()
        if not row:
            return []
        data = row['files_json']
        # Decompress if stored as bytes (compressed), fall back to plain JSON for
        # rows written by older versions of the app.
        if isinstance(data, (bytes, bytearray)):
            return json.loads(zlib.decompress(data).decode())
        return json.loads(data)


def db_has_file_results(tab, conn=None):
    """Whether a stored row exists for this tab — distinct from an empty list.

    Lets callers with a legacy fallback (e.g. the 'triage' subset, absent
    until the first post-upgrade audit) tell "no row yet" apart from a
    legitimately empty result.
    """
    with _reading(conn) as c:
        return c.execute(
            'SELECT 1 FROM file_results WHERE tab = ?', (tab,)
        ).fetchone() is not None


def db_stream_file_results(tab, chunk_size=1 << 20):
    """Yield the stored file list as raw JSON byte chunks, without parsing it.

    For very large libraries the decoded JSON is ~1 GB and the parsed object
    graph several times that; serving the stored JSON straight through keeps the
    peak at roughly the compressed blob size plus one chunk.
    """
    conn = _db_conn()
    try:
        row = conn.execute('SELECT files_json FROM file_results WHERE tab = ?', (tab,)).fetchone()
    finally:
        conn.close()
    if not row:
        yield b'[]'
        return
    data = row['files_json']
    if isinstance(data, (bytes, bytearray)):
        dobj = zlib.decompressobj()
        for i in range(0, len(data), chunk_size):
            yield dobj.decompress(data[i:i + chunk_size])
        yield dobj.flush()
    else:
        yield data.encode('utf-8', errors='replace')


def db_prepare_file_signatures(sigs):
    """Compress a signature map ready for `db_save_file_signatures` — outside any lock.

    Batch by batch like the file lists (SCAN SC8): as one string and its bytes
    a map of 350,000 paths was 93 MB held for the length of the call, at what
    is the scan's peak once the file lists no longer are. 6 MB this way, the
    same blob, and no slower (`dict(islice(...))` batches, no per-path loop).
    """
    return PreparedFileResults(len(sigs), _compress_json(sigs))


def db_save_file_signatures(tab, sigs, conn=None):
    """Persist the compact per-file diff signature map ({path: bitmask}).

    Stored separately from the full file lists so the next audit can diff
    against the previous scan without deserializing two multi-GB record lists.
    `sigs` is a map, or an already-compressed blob.
    """
    prepared = sigs if isinstance(sigs, PreparedFileResults) else db_prepare_file_signatures(sigs)
    with _writing(conn) as c:
        c.execute(
            'INSERT OR REPLACE INTO file_results (tab, files_json) VALUES (?, ?)',
            (f'{tab}_sigs', prepared.blob)
        )


def db_load_file_signatures(tab, conn=None):
    with _reading(conn) as c:
        row = c.execute('SELECT files_json FROM file_results WHERE tab = ?', (f'{tab}_sigs',)).fetchone()
        if not row:
            return {}
        data = row['files_json']
        if isinstance(data, (bytes, bytearray)):
            return json.loads(zlib.decompress(data).decode())
        return json.loads(data)


# The library's file identities, for telling a moved file from a new one (New
# in the library, 2026-11-20). `audit.library_keys` is one signed 64-bit key per
# library file; stored raw, because hashes don't compress, and never read as
# JSON: `/api/files` serves only `media` and `torrents`.
_LIBRARY_KEYS_TAB = 'media_keys'


def db_save_library_keys(keys, conn=None):
    """Persist `audit.library_keys`' array (or its bytes) for the next scan's
    diff. The array is bound through its own buffer, never copied to bytes.

    Written only when it differs from what's stored: a library's unlinked files
    rarely change between scans (imports arrive linked), and reading the row to
    compare costs a quarter of writing it (0.5 against 1.8 ms at 350,000 library
    files). In the caller's transaction, so the comparison and the write are one."""
    blob = keys if isinstance(keys, (bytes, bytearray)) else memoryview(keys).cast('B')
    with _writing(conn) as c:
        row = c.execute('SELECT files_json FROM file_results WHERE tab = ?',
                        (_LIBRARY_KEYS_TAB,)).fetchone()
        stored = row['files_json'] if row is not None else None
        # Lengths first, then bytes against bytes: a memoryview compares item
        # by item, 0.57 ms here against 0.02.
        if (isinstance(stored, (bytes, bytearray)) and len(stored) == len(blob)
                and stored == bytes(blob)):
            return
        c.execute('INSERT OR REPLACE INTO file_results (tab, files_json) VALUES (?, ?)',
                  (_LIBRARY_KEYS_TAB, blob))


def db_load_upload_points(conn=None):
    """Prune's upload points, `[(iso day, blob)]` oldest first (PRUNE P7)."""
    with _reading(conn) as c:
        return [(r['day'], r['data']) for r in
                c.execute('SELECT day, data FROM torrent_upload_points ORDER BY day').fetchall()]


def db_apply_upload_point(plan, conn=None):
    """Write `prune.plan_upload_point`'s plan: its points, then its deletes, and
    the baseline (P14) when the scan took one, which never replaces a stored one."""
    if not plan:
        return
    with _writing(conn) as c:
        for day, blob in plan.get('write', {}).items():
            c.execute('INSERT OR REPLACE INTO torrent_upload_points (day, data) VALUES (?, ?)',
                      (day, blob))
        for day in plan.get('delete', ()):
            c.execute('DELETE FROM torrent_upload_points WHERE day = ?', (day,))
        if plan.get('baseline'):
            day, blob = plan['baseline']
            c.execute('INSERT OR IGNORE INTO torrent_upload_baseline (id, day, data) '
                      'VALUES (1, ?, ?)', (day, blob))


def db_has_upload_baseline(conn=None):
    """Whether Prune's one-time baseline (P14) is stored."""
    with _reading(conn) as c:
        return c.execute('SELECT 1 FROM torrent_upload_baseline WHERE id = 1').fetchone() is not None


def db_load_upload_baseline(conn=None):
    """Prune's one-time baseline (P14) as `(iso day, blob)`, or None before it's taken."""
    with _reading(conn) as c:
        r = c.execute('SELECT day, data FROM torrent_upload_baseline WHERE id = 1').fetchone()
        return (r['day'], r['data']) if r else None


def db_load_library_keys(conn=None):
    """The previous scan's library keys as an `array('q')`, or `None` when there
    are none to read (a database from before they were stored): could not ask,
    so the caller counts as it did before."""
    with _reading(conn) as c:
        row = c.execute('SELECT files_json FROM file_results WHERE tab = ?',
                        (_LIBRARY_KEYS_TAB,)).fetchone()
        blob = row['files_json'] if row else None
    if not isinstance(blob, (bytes, bytearray)):
        return None
    out = array('q')
    if len(blob) % out.itemsize:
        return None
    out.frombytes(blob)
    return out


# ---------------------------------------------------------------------------
# App meta (small key/value rows: scan markers, counters, stats)
# ---------------------------------------------------------------------------

def db_get_meta(key, default=None, conn=None):
    with _reading(conn) as c:
        row = c.execute('SELECT value FROM app_meta WHERE key = ?', (key,)).fetchone()
        return json.loads(row['value']) if row else default


def db_set_meta(key, value, conn=None):
    with _writing(conn) as c:
        c.execute(
            'INSERT OR REPLACE INTO app_meta (key, value) VALUES (?, ?)',
            (key, json.dumps(value))
        )


def db_delete_meta(key, conn=None):
    with _writing(conn) as c:
        c.execute('DELETE FROM app_meta WHERE key = ?', (key,))


# Serializes read-modify-write on a single app_meta row. One process, several
# threads: the audit advances `ns_progress` once per scan while the workflow
# endpoints credit trumps and backfills from their own request threads.
#
# Since Phase 13 it also guards the whole publish (`db_publish`), which is where
# the audit's own `ns_progress` write now lives. Everyone takes this lock
# *before* the SQLite write lock, never after — see `db_publish` for why the
# other order deadlocks and loses a credit.
_meta_lock = threading.RLock()


def db_update_meta(key, fn, default=None, conn=None):
    """Read-modify-write one app_meta row atomically. Returns the stored value.

    `fn` receives the current value and returns the new one. The lock matters
    because `ns_progress` is advanced from two directions — the audit, once per
    scan, and the event endpoints (a trump swap, a confirmed backfill) on their
    own threads — so a plain get/modify/set pair drops whichever write lost the
    race, silently and permanently: these counters are cumulative, so a lost
    increment is never recovered by the next one.

    Inside a `db_publish` the caller already holds `_meta_lock` **and** the
    SQLite write lock, so the read and the write happen on that transaction and
    the lock is not taken again — taking it twice would deadlock, and reading
    outside the transaction would read a generation the publish is replacing.
    """
    if conn is not None:
        value = fn(db_get_meta(key, default, conn=conn))
        db_set_meta(key, value, conn=conn)
        return value
    with _meta_lock:
        value = fn(db_get_meta(key, default))
        db_set_meta(key, value)
        return value


# ---------------------------------------------------------------------------
# History
# ---------------------------------------------------------------------------

def db_save_history(hist, conn=None):
    with _writing(conn) as c:
        c.execute(
            'INSERT OR REPLACE INTO history (id, hourly_stats, daily_stats) VALUES (1, ?, ?)',
            (json.dumps(hist.get('hourly_stats', [])), json.dumps(hist.get('daily_stats', [])))
        )


def db_load_history(conn=None):
    with _reading(conn) as c:
        row = c.execute('SELECT hourly_stats, daily_stats FROM history WHERE id = 1').fetchone()
        if row:
            return {
                'hourly_stats': json.loads(row['hourly_stats']),
                'daily_stats':  json.loads(row['daily_stats']),
            }
        return {"hourly_stats": [], "daily_stats": []}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def db_load_config():
    conn = _db_conn()
    try:
        row = conn.execute('SELECT config_json FROM config WHERE id = 1').fetchone()
        if row:
            return {**DEFAULT_CONFIG, **json.loads(row['config_json'])}
        return dict(DEFAULT_CONFIG)
    finally:
        conn.close()


def db_save_config(conf):
    conn = _db_conn()
    try:
        conn.execute(
            'INSERT OR REPLACE INTO config (id, config_json) VALUES (1, ?)',
            (json.dumps(conf),)
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------

# Caps on the exclusion list. These are enforced here, on the config POST — and
# they must also be enforced by /api/workflows/exclude, which writes the same key
# through db_save_config (a bare INSERT OR REPLACE that validates nothing). A
# click-through session on Cleanup or Triage could otherwise write a list the
# Config page then refuses to save, and the resulting error blocks *every
# unrelated setting on that page* until the user finds and hand-trims the list.
# Same call as #21's schemeless-URL warning: an install must not be locked out of
# its own settings by a value it did not type. Exported so the endpoint enforces
# these numbers rather than a second copy of them.
EXCLUSION_PATTERNS_MAX = 100
EXCLUSION_PATTERN_MAX_CHARS = 200
# Dismissed exclusion suggestions: an id is a kind and a folder name, so the
# cap is generous; it only stops a runaway client growing the config row.
EXCLUSION_SUGGESTIONS_DISMISSED_MAX = 500
EXCLUSION_SUGGESTION_ID_MAX_CHARS = 300


def validate_config(data):
    """Validate config POST data. Returns a list of error strings (empty = valid)."""
    errors = []

    ts = data.get('TORRENT_SOURCE')
    if ts is not None and ts not in ('qbit', 'qui'):
        errors.append("TORRENT_SOURCE must be 'qbit' or 'qui'")

    wd = data.get('WATCHDOG_COOLDOWN')
    if wd is not None:
        try:
            if int(wd) < 10:
                errors.append("WATCHDOG_COOLDOWN must be at least 10")
        except (ValueError, TypeError):
            errors.append("WATCHDOG_COOLDOWN must be an integer")

    si = data.get('SCHEDULED_INTERVAL')
    if si is not None:
        try:
            if int(si) < 10:
                errors.append("SCHEDULED_INTERVAL must be at least 10")
        except (ValueError, TypeError):
            errors.append("SCHEDULED_INTERVAL must be an integer")

    for key in ('OR_RATIO', 'NI_RATIO', 'DUP_RATIO'):
        val = data.get(key)
        if val is not None:
            try:
                fval = float(val)
                if not (0.001 <= fval <= 1.0):
                    errors.append(f"{key} must be between 0.001 and 1.0")
            except (ValueError, TypeError):
                errors.append(f"{key} must be a number")

    # Score weights are relative, so only the ratio between them matters — any
    # non-negative number is valid. The one illegal state is all four at zero,
    # which would leave nothing to score. Missing keys fall back to their
    # non-zero defaults on save, so that state needs all four sent as zero.
    supplied_weights = []
    for key in SCORE_WEIGHT_KEYS:
        val = data.get(key)
        if val is None:
            continue
        try:
            fval = float(val)
        except (ValueError, TypeError):
            errors.append(f"{key} must be a number")
            continue
        if fval < 0:
            errors.append(f"{key} must not be negative")
        elif fval > 1000:
            errors.append(f"{key} must not exceed 1000")
        else:
            supplied_weights.append(fval)
    if len(supplied_weights) == len(SCORE_WEIGHT_KEYS) and sum(supplied_weights) <= 0:
        errors.append("At least one score category must have a weight above zero")

    qb_host = data.get('QB_HOST')
    if qb_host is not None and str(qb_host) and not str(qb_host).strip():
        errors.append("QB_HOST must not be blank whitespace (use empty string to leave unconfigured)")

    patterns = data.get('EXCLUSION_PATTERNS')
    if patterns is not None:
        if not isinstance(patterns, list):
            errors.append("EXCLUSION_PATTERNS must be a list")
        else:
            if len(patterns) > EXCLUSION_PATTERNS_MAX:
                errors.append(
                    f"EXCLUSION_PATTERNS must not exceed {EXCLUSION_PATTERNS_MAX} patterns")
            for i, p in enumerate(patterns):
                if not isinstance(p, str):
                    errors.append(f"EXCLUSION_PATTERNS[{i}] must be a string")
                elif len(p) > EXCLUSION_PATTERN_MAX_CHARS:
                    errors.append(f"EXCLUSION_PATTERNS[{i}] must not exceed "
                                  f"{EXCLUSION_PATTERN_MAX_CHARS} characters")

    dismissed = data.get('EXCLUSION_SUGGESTIONS_DISMISSED')
    if dismissed is not None:
        if not isinstance(dismissed, list):
            errors.append("EXCLUSION_SUGGESTIONS_DISMISSED must be a list")
        elif len(dismissed) > EXCLUSION_SUGGESTIONS_DISMISSED_MAX:
            errors.append(f"EXCLUSION_SUGGESTIONS_DISMISSED must not exceed "
                          f"{EXCLUSION_SUGGESTIONS_DISMISSED_MAX} entries")
        elif any(not isinstance(s, str) or len(s) > EXCLUSION_SUGGESTION_ID_MAX_CHARS for s in dismissed):
            errors.append(f"EXCLUSION_SUGGESTIONS_DISMISSED entries must be strings of at most "
                          f"{EXCLUSION_SUGGESTION_ID_MAX_CHARS} characters")

    for key, label in MEDIA_SERVER_URL_KEYS:
        problem = url_problem(label, data.get(key))
        if problem:
            errors.append(problem)

    users = data.get('PRUNE_WATCH_USERS')
    if users is not None:
        if not isinstance(users, list):
            errors.append("PRUNE_WATCH_USERS must be a list or null")
        elif len(users) > PRUNE_WATCH_USERS_MAX:
            errors.append(f"PRUNE_WATCH_USERS must not exceed {PRUNE_WATCH_USERS_MAX} entries")
        elif any(not isinstance(u, (str, int)) or isinstance(u, bool) or len(str(u)) > 40
                 for u in users):
            errors.append("PRUNE_WATCH_USERS entries must be account ids")

    rules = data.get('PRUNE_TRACKER_RULES')
    if rules is not None:
        if not isinstance(rules, dict):
            errors.append("PRUNE_TRACKER_RULES must be an object")
        elif len(rules) > PRUNE_TRACKER_RULES_MAX:
            errors.append(f"PRUNE_TRACKER_RULES must not exceed {PRUNE_TRACKER_RULES_MAX} trackers")
        else:
            for name, rule in rules.items():
                if not isinstance(name, str) or not name or len(name) > 200:
                    errors.append("PRUNE_TRACKER_RULES keys must be tracker names")
                    break
                if not isinstance(rule, dict):
                    errors.append(f"PRUNE_TRACKER_RULES[{name}] must be an object")
                    break
                days = rule.get('min_seed_days', 0)
                if isinstance(days, bool) or not isinstance(days, (int, float)) \
                        or not (0 <= days <= PRUNE_MIN_SEED_DAYS_MAX):
                    errors.append(f"PRUNE_TRACKER_RULES[{name}].min_seed_days must be "
                                  f"0 to {PRUNE_MIN_SEED_DAYS_MAX}")
                    break

    for key in ('PRUNE_KEEP_LABEL', 'PRUNE_KEEP_TAG'):
        val = data.get(key)
        if val is not None and (not isinstance(val, str) or len(val) > PRUNE_LABEL_MAX_CHARS):
            errors.append(f"{key} must be text of at most {PRUNE_LABEL_MAX_CHARS} characters")

    presets = data.get('MEDIA_SERVER_EXCLUSION_PRESETS')
    if presets is not None:
        allowed_presets = {'plex', 'jellyfin', 'emby', 'kodi', 'ums'}
        if not isinstance(presets, list):
            errors.append("MEDIA_SERVER_EXCLUSION_PRESETS must be a list")
        elif len(presets) > len(allowed_presets):
            errors.append("MEDIA_SERVER_EXCLUSION_PRESETS contains too many entries")
        else:
            for i, preset in enumerate(presets):
                if str(preset).lower() not in allowed_presets:
                    errors.append(f"MEDIA_SERVER_EXCLUSION_PRESETS[{i}] must be one of plex, jellyfin, emby, kodi, ums")

    disc_presets = data.get('DISC_RIP_EXCLUSION_PRESETS')
    if disc_presets is not None:
        allowed_disc_presets = {'bluray', 'dvd'}
        if not isinstance(disc_presets, list):
            errors.append("DISC_RIP_EXCLUSION_PRESETS must be a list")
        elif len(disc_presets) > len(allowed_disc_presets):
            errors.append("DISC_RIP_EXCLUSION_PRESETS contains too many entries")
        else:
            for i, preset in enumerate(disc_presets):
                if str(preset).lower() not in allowed_disc_presets:
                    errors.append(f"DISC_RIP_EXCLUSION_PRESETS[{i}] must be one of bluray, dvd")

    # Hard error: these keys are new, so nothing can already be stored in one and
    # no existing install can be locked out of its own settings page by this.
    for key, _api_key, label in EXTERNAL_URL_KEYS:
        if key in data:
            problem = url_problem(label, data.get(key))
            if problem:
                errors.append(problem)

    arr_connections = data.get('ARR_CONNECTIONS')
    if arr_connections is not None:
        if not isinstance(arr_connections, list):
            errors.append("ARR_CONNECTIONS must be a list")
        elif len(arr_connections) > 50:
            errors.append("ARR_CONNECTIONS must not exceed 50 connections")
        else:
            seen_ids = set()
            for i, conn in enumerate(arr_connections):
                if not isinstance(conn, dict):
                    errors.append(f"ARR_CONNECTIONS[{i}] must be an object")
                    continue
                service = str(conn.get('service', '')).lower()
                if service not in ('sonarr', 'radarr'):
                    errors.append(f"ARR_CONNECTIONS[{i}].service must be 'sonarr' or 'radarr'")
                conn_id = str(conn.get('id', '')).strip()
                if not conn_id:
                    errors.append(f"ARR_CONNECTIONS[{i}].id is required")
                elif conn_id in seen_ids:
                    errors.append(f"ARR_CONNECTIONS[{i}].id must be unique")
                seen_ids.add(conn_id)
                if conn.get('base_url') and len(str(conn.get('base_url'))) > 300:
                    errors.append(f"ARR_CONNECTIONS[{i}].base_url is too long")
                if conn.get('url') and len(str(conn.get('url'))) > 300:
                    errors.append(f"ARR_CONNECTIONS[{i}].url is too long")
                # _merge_arr_connection_secrets copies every incoming key
                # verbatim, so a field with no validator here is stored entirely
                # unchecked. This one goes straight into a browser address bar.
                ext_problem = url_problem(
                    f"ARR_CONNECTIONS[{i}].external_url", conn.get('external_url'))
                if ext_problem:
                    errors.append(ext_problem)
                if conn.get('media_path') and len(str(conn.get('media_path'))) > 300:
                    errors.append(f"ARR_CONNECTIONS[{i}].media_path is too long")
                if conn.get('local_media_path') and len(str(conn.get('local_media_path'))) > 300:
                    errors.append(f"ARR_CONNECTIONS[{i}].local_media_path is too long")

    return errors


# ---------------------------------------------------------------------------
# Change log
# ---------------------------------------------------------------------------

def db_save_change_log_entry(ran_at, health_score, trigger, source, diff, conn=None):
    with _writing(conn) as c:
        c.execute(
            'INSERT INTO change_log (ran_at, health_score, trigger, source, diff_json) VALUES (?,?,?,?,?)',
            (ran_at, health_score, trigger, source, json.dumps(diff))
        )


def db_get_change_log(limit=500):
    conn = _db_conn()
    try:
        rows = conn.execute(
            '''SELECT cl.id, cl.ran_at, cl.health_score, cl.trigger, cl.source, cl.diff_json, ar.duration_seconds
               FROM change_log cl
               LEFT JOIN audit_runs ar ON ar.ran_at = cl.ran_at
               ORDER BY cl.ran_at DESC LIMIT ?''',
            (limit,)
        ).fetchall()
        return [
            {**{k: row[k] for k in ('id', 'ran_at', 'health_score', 'trigger', 'source')},
             'duration_seconds': row['duration_seconds'],
             'diff': json.loads(row['diff_json'])}
            for row in rows
        ]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Upload snapshots
# ---------------------------------------------------------------------------

def db_save_upload_snapshot(snapshot_dict, source='qbit', conn=None):
    with _writing(conn) as c:
        c.execute(
            'INSERT INTO upload_snapshots (taken_at, snapshot, source) VALUES (?, ?, ?)',
            (datetime.now().isoformat(), json.dumps(snapshot_dict), source)
        )
        # Keep at most 1000 rows — delete oldest beyond that
        c.execute('''
            DELETE FROM upload_snapshots WHERE id NOT IN (
                SELECT id FROM upload_snapshots ORDER BY id DESC LIMIT 1000
            )
        ''')


def db_get_upload_snapshots(since_days=90, from_date=None, to_date=None, conn=None):
    with _reading(conn) as c:
        if from_date or to_date:
            conditions, params = [], []
            if from_date:
                conditions.append('taken_at >= ?')
                params.append(from_date)
            if to_date:
                to_ceil = to_date if len(to_date) > 10 else to_date + 'T23:59:59.999999'
                conditions.append('taken_at <= ?')
                params.append(to_ceil)
            where = ' AND '.join(conditions)
            rows = c.execute(
                f'SELECT taken_at, snapshot, source FROM upload_snapshots WHERE {where} ORDER BY taken_at ASC',
                params
            ).fetchall()
        elif since_days == 0:
            rows = c.execute(
                'SELECT taken_at, snapshot, source FROM upload_snapshots ORDER BY taken_at ASC'
            ).fetchall()
        else:
            cutoff = (datetime.now() - timedelta(days=since_days)).isoformat()
            rows = c.execute(
                'SELECT taken_at, snapshot, source FROM upload_snapshots WHERE taken_at >= ? ORDER BY taken_at ASC',
                (cutoff,)
            ).fetchall()
        return [{'taken_at': r['taken_at'], 'snapshot': json.loads(r['snapshot']), 'source': r['source']} for r in rows]


def db_delete_upload_snapshots(from_date_str, to_date_str=None):
    """Delete upload_snapshots (and audit_runs) within a datetime range.

    Either bound may be None/'' for open-ended queries.
    Returns (0,0) if both bounds are empty (safety guard).
    """
    conn = _db_conn()
    try:
        to_ceil = None
        if to_date_str:
            to_ceil = to_date_str if len(to_date_str) > 16 else to_date_str + ':59.999999'

        if from_date_str and to_ceil:
            c1 = conn.execute(
                "DELETE FROM upload_snapshots WHERE taken_at >= ? AND taken_at <= ?",
                (from_date_str, to_ceil)
            )
            c2 = conn.execute(
                "DELETE FROM audit_runs WHERE ran_at >= ? AND ran_at <= ?",
                (from_date_str, to_ceil)
            )
        elif from_date_str:
            c1 = conn.execute(
                "DELETE FROM upload_snapshots WHERE taken_at >= ?",
                (from_date_str,)
            )
            c2 = conn.execute(
                "DELETE FROM audit_runs WHERE ran_at >= ?",
                (from_date_str,)
            )
        elif to_ceil:
            c1 = conn.execute(
                "DELETE FROM upload_snapshots WHERE taken_at <= ?",
                (to_ceil,)
            )
            c2 = conn.execute(
                "DELETE FROM audit_runs WHERE ran_at <= ?",
                (to_ceil,)
            )
        else:
            return 0, 0
        conn.commit()
        return c1.rowcount, c2.rowcount
    finally:
        conn.close()


def db_retag_upload_snapshots(from_date_str, source, to_date_str=None):
    """Set source on upload_snapshots AND audit_runs within a datetime range.

    Either bound may be None/'' for open-ended queries (e.g. "everything up to to_date").
    to_date_str is inclusive to the end of the specified minute — appends :59.999999
    for HH:MM-precision values.
    Returns (upload_snapshots_updated, audit_runs_updated). Returns (0,0) if both bounds empty.
    """
    conn = _db_conn()
    try:
        to_ceil = None
        if to_date_str:
            to_ceil = to_date_str if len(to_date_str) > 16 else to_date_str + ':59.999999'

        if from_date_str and to_ceil:
            c1 = conn.execute(
                "UPDATE upload_snapshots SET source = ? WHERE taken_at >= ? AND taken_at <= ?",
                (source, from_date_str, to_ceil)
            )
            c2 = conn.execute(
                "UPDATE audit_runs SET source = ? WHERE ran_at >= ? AND ran_at <= ?",
                (source, from_date_str, to_ceil)
            )
        elif from_date_str:
            c1 = conn.execute(
                "UPDATE upload_snapshots SET source = ? WHERE taken_at >= ?",
                (source, from_date_str)
            )
            c2 = conn.execute(
                "UPDATE audit_runs SET source = ? WHERE ran_at >= ?",
                (source, from_date_str)
            )
        elif to_ceil:
            c1 = conn.execute(
                "UPDATE upload_snapshots SET source = ? WHERE taken_at <= ?",
                (source, to_ceil)
            )
            c2 = conn.execute(
                "UPDATE audit_runs SET source = ? WHERE ran_at <= ?",
                (source, to_ceil)
            )
        else:
            return 0, 0
        conn.commit()
        return c1.rowcount, c2.rowcount
    finally:
        conn.close()


def db_count_upload_snapshots_by_source():
    """Return {source: count} for all upload snapshots."""
    conn = _db_conn()
    try:
        rows = conn.execute(
            "SELECT source, COUNT(*) as cnt FROM upload_snapshots GROUP BY source"
        ).fetchall()
        return {r['source']: r['cnt'] for r in rows}
    finally:
        conn.close()


def db_get_latest_upload_snapshot():
    conn = _db_conn()
    try:
        row = conn.execute(
            'SELECT snapshot FROM upload_snapshots ORDER BY taken_at DESC LIMIT 1'
        ).fetchone()
        return json.loads(row['snapshot']) if row else None
    finally:
        conn.close()
