import os
import re
import json
import time
import posixpath
import random
import socket
import threading
import logging
import secrets
import functools
import ipaddress
import urllib.parse
import urllib.error
from datetime import datetime, timedelta

from flask import Flask, g, jsonify, request, send_from_directory
from flask_cors import CORS

import arr_queue
import rounds
import sources
from db import (
    DATA_DIR,
    DEFAULT_CONFIG, SCORE_WEIGHT_KEYS, API_URL_KEYS, url_problem,
    EXCLUSION_PATTERNS_MAX, EXCLUSION_PATTERN_MAX_CHARS,
    init_db,
    db_load_config, db_save_config, validate_config,
    db_load_results, db_save_results,
    db_load_file_results, db_stream_file_results, db_has_file_results,
    db_read_snapshot,
    db_save_history,
    db_get_recent_runs, db_count_runs_since,
    db_clear_audit_history,
    db_get_upload_snapshots,
    db_retag_upload_snapshots, db_count_upload_snapshots_by_source,
    db_delete_upload_snapshots,
    db_get_change_log,
    db_get_latest_upload_snapshot,
    db_save_audit,
    db_get_meta, db_set_meta, db_update_meta, db_delete_meta,
    db_load_upload_points, db_load_upload_baseline,
)
from state import (
    get_state, set_state, try_start_scanning,
    note_workflow_request_start, note_workflow_request_end, workflow_active,
)
from audit import run_audit_process, process_health_metrics, compute_upload_stats, compute_previous_upload, _is_not_imported_torrent, cleanup_working_set, _compute_cross_seed_stats, torrent_record_key, SCAN_ONLY_DETAILS, _is_sample_path, pending_exclusion_suggestions, triage_row_keys
from arr import _test_arr_connection, arr_rescan, arr_search, arr_title_for_folder, fetch_arr_poster, fetch_arr_media_index_result, fetch_arr_media_index_with_roots, media_path_key, VIDEO_EXTENSIONS, queue_records_for_item, queue_record_waiting, arr_year_ok, rank_arr_candidates, test_arr_connections, fetch_arr_indexers, fetch_release_matrix, season_episodes_from_name, sonarr_episodes_by_file, grab_release, normalize_arr_connections, link_base, poll_queue_until_clear, force_manual_import_by_id, force_import_files, get_arr_file_id, read_arr_file_id, parse_release_info_for_path, fetch_arr_all_titles, fetch_arr_all_titles_result, title_match_keys, title_alias_keys, with_title_aliases, compare_release_quality, parse_quality_name, parse_trump_pm, title_soft_match, release_match_cache_clear, _arr_candidate_score, rank_trump_replacements, rank_trumped_candidates, trump_replacements_held, release_quality_rank, sonarr_series_episodes, arr_import_target, _release_group_tag, _release_name_key, parse_release_info, tracker_matches_indexer
from scripts import (build_cleanup_script, build_dedupe_report, build_dedupe_script,
                     dedupe_script_units, dedupe_group_count)
from exclusions import reads_bracket_as_glob
from media_server_exclusions import normalize_disc_rip_presets, normalize_media_server_presets, is_always_excluded_path
from watchdog_handler import restart_watchdog, start_watchdog, _scheduled_audit_loop, nudge_watchdog
from debug import (
    install_ring_buffer, build_debug_report, memory_pressure, cgroup_oom_events,
    start_memory_monitor, record_heavy_request, malloc_trim, process_rss_mb,
)

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger(__name__)

APP_VERSION = "1.9.0"

# Keep the last ~400 log records in memory for /api/debug/report
install_ring_buffer()

# Always-on memory timeline (60s samples + persisted hourly aggregates) so the
# debug report can show whether RSS climbs continuously (leak) or staircases at
# scans / workflow page loads (allocator ratchet).
start_memory_monitor()

# Native crashes (SIGSEGV/SIGABRT) dump Python tracebacks to stderr → docker logs
import faulthandler
faulthandler.enable()


def _log_thread_exception(args):
    # Default excepthook prints to stderr only, bypassing the ring buffer —
    # route background-thread crashes (audit, watchdog, workflows) into logging
    # so they appear in /api/debug/report.
    log.error("Unhandled exception in thread '%s'",
              getattr(args.thread, 'name', '?'),
              exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


threading.excepthook = _log_thread_exception

app = Flask(__name__, static_folder='frontend/dist', static_url_path='')
# Allow requests from localhost and private network ranges (LAN self-hosting).
# Wildcard CORS would allow any website to probe this server from a visitor's browser.
_CORS_ORIGINS = os.environ.get('CORS_ORIGINS', '').strip()
CORS(app, origins=_CORS_ORIGINS.split(',') if _CORS_ORIGINS else [
    "http://localhost:8677", "http://127.0.0.1:8677",
    # Accept any private-range origin by regex — flask-cors supports this
    r"http://192\.168\.\d+\.\d+(:\d+)?",
    r"http://10\.\d+\.\d+\.\d+(:\d+)?",
    r"http://172\.(1[6-9]|2\d|3[01])\.\d+\.\d+(:\d+)?",
])

AUDITORR_PORT   = int(os.environ.get('AUDITORR_PORT', 8677))
AUDITORR_SECRET = os.environ.get('AUDITORR_SECRET', '').strip()
# #18: with no secret configured, only local (loopback/private-range) clients
# are served — a port-forwarded or otherwise internet-reachable instance no
# longer runs open. A configured secret is enforced for every client.
# AUDITORR_REQUIRE_AUTH=true drops the local exemption entirely (strict mode).
AUDITORR_REQUIRE_AUTH = os.environ.get(
    'AUDITORR_REQUIRE_AUTH', '').strip().lower() in ('1', 'true', 'yes')


def _parse_trusted_networks(raw):
    # Extra CIDRs treated as local, e.g. Tailscale's 100.64.0.0/10 — those
    # aren't RFC1918 so the built-in private-range check won't cover them.
    nets = []
    for part in raw.split(','):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            log.warning("Ignoring invalid AUDITORR_TRUSTED_NETWORKS entry: %r", part)
    return nets


AUDITORR_TRUSTED_NETWORKS = _parse_trusted_networks(
    os.environ.get('AUDITORR_TRUSTED_NETWORKS', ''))

# Initialise DB tables and run JSON migrations on import
init_db()

# Start the scheduled fallback audit loop
threading.Thread(target=_scheduled_audit_loop, daemon=True).start()

# ---------------------------------------------------------------------------
# Auth middleware
# ---------------------------------------------------------------------------

def _is_local_client(addr):
    # remote_addr only — X-Forwarded-For is attacker-controlled and trusting it
    # would let a remote client spoof a private address. Behind a same-host or
    # LAN reverse proxy the proxy's address is what's (correctly) evaluated.
    if not addr:
        return False
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    # is_private covers loopback, RFC1918, IPv6 ULA and link-local; on modern
    # Python it tracks the IANA registry, so other non-internet-routable blocks
    # (TEST-NETs, benchmarking) also pass — harmless, they can't arrive from
    # the internet as source addresses.
    return ip.is_private or any(ip in net for net in AUDITORR_TRUSTED_NETWORKS)


def require_auth(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if AUDITORR_SECRET:
            # A configured secret is enforced for every client, local included.
            # Header only — a secret in the query string leaks into logs and
            # browser history.
            provided = request.headers.get('X-Auditorr-Secret') or ''
            if not secrets.compare_digest(provided, AUDITORR_SECRET):
                return jsonify({"status": "error", "message": "Unauthorized"}), 401
            return f(*args, **kwargs)
        if AUDITORR_REQUIRE_AUTH:
            # Strict mode with nothing to authenticate against: refuse rather
            # than run open. 503, not 401 — no credential could succeed.
            return jsonify({
                "status": "error",
                "code": "auth_not_configured",
                "message": "AUDITORR_REQUIRE_AUTH is set but AUDITORR_SECRET is "
                           "not. Set AUDITORR_SECRET in the container environment "
                           "and restart auditorr.",
            }), 503
        if _is_local_client(request.remote_addr):
            return f(*args, **kwargs)
        # No secret configured and a non-local client: fail closed (#18) with a
        # generic 401 that doesn't reveal whether a secret exists.
        return jsonify({"status": "error", "message": "Unauthorized"}), 401
    return decorated


def _is_source_error_status(status):
    if not isinstance(status, str):
        return False
    return status.startswith((
        'qBittorrent error',
        'qBittorrent connection error',
        'qui error',
        'qui connection error',
        'qui HTTP error',
        # A refused scan (the source plausibility guard). Listed here for the
        # startup retry above all: a client still loading its session answers
        # with few or no torrents, which is precisely what the guard refuses,
        # and 60 seconds later it answers properly.
        'Source anomaly',
    ))

# ---------------------------------------------------------------------------
# Heavy-endpoint memory hooks
# ---------------------------------------------------------------------------
# These endpoints deserialize the stored file lists in full — a multi-GB object
# graph on 500K+ file libraries. RSS is recorded around each call for the debug
# report's heavy_requests ring, and freed pages are handed back to the OS after
# the response is built so a workflow page visit doesn't permanently ratchet
# the process footprint. Exact paths, so generate/status polls don't match.

_HEAVY_MEM_PATHS = frozenset({
    '/api/workflows/triage',
    '/api/workflows/cleanup',
    '/api/workflows/dedupe',
    '/api/workflows/acquire_candidates',
    '/api/workflows/generate',
})


def _is_heavy_mem_path(path):
    return path in _HEAVY_MEM_PATHS or path.startswith('/api/actions/script/')


@app.before_request
def _heavy_request_mem_start():
    if _is_heavy_mem_path(request.path):
        g._heavy_mem_probe = (time.time(), process_rss_mb())


@app.after_request
def _heavy_request_mem_end(response):
    probe = g.pop('_heavy_mem_probe', None)
    if probe is not None:
        started, rss_before = probe
        rss_after = process_rss_mb()
        # The handler's parsed file lists are unreferenced once it returns —
        # trim so their pages actually leave the process instead of ratcheting.
        malloc_trim()
        record_heavy_request(request.path, rss_before, rss_after, process_rss_mb(),
                             round((time.time() - started) * 1000))
    return response


# ---------------------------------------------------------------------------
# Workflow activity hooks — background scans (watchdog / scheduled) defer
# while a workflow session is in use so scan RSS and request RSS don't stack
# (see state.workflow_active). Status/active polls are excluded: the frontend
# polls watch_import/active every 5s unconditionally, and counting those
# would keep the signal fresh forever.
# ---------------------------------------------------------------------------

def _is_workflow_activity_path(path):
    if path.startswith('/api/actions/script/'):
        return True
    if not path.startswith('/api/workflows/'):
        return False
    return not path.endswith(('/status', '/active'))


@app.before_request
def _workflow_activity_start():
    if _is_workflow_activity_path(request.path):
        g._workflow_activity = True
        note_workflow_request_start()


@app.teardown_request
def _workflow_activity_end(exc=None):
    # teardown_request (not after_request) so the in-flight counter can't
    # leak upward when a handler raises.
    if g.pop('_workflow_activity', False):
        note_workflow_request_end()


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def _torrent_source_configured(cfg):
    source = cfg.get('TORRENT_SOURCE', 'qbit')
    host_key = 'QUI_HOST' if source == 'qui' else 'QB_HOST'
    return bool(cfg.get(host_key))


def _handle_aborted_scan():
    """Detect a scan that never finished because the process died mid-run.

    The audit writes a scan marker at start and removes it on any normal exit
    (success or handled error). A marker still present at boot means the
    previous process was killed — almost always the container being OOM-killed
    or restarted — so record an 'aborted' audit run (visible in Audit History)
    and bump the consecutive-abort streak. Returns the current streak.
    """
    marker = db_get_meta('scan_marker')
    if not marker:
        return 0
    streak = int(db_get_meta('consecutive_aborted_scans', 0) or 0) + 1
    db_set_meta('consecutive_aborted_scans', streak)
    db_set_meta('last_aborted_scan', {**marker, 'detected_at': datetime.now().isoformat(timespec='seconds')})
    db_delete_meta('scan_marker')

    # The kernel's per-cgroup oom_kill counter survives worker restarts (it only
    # resets when the container is recreated), so an increment here is hard
    # evidence the death was an OOM kill rather than e.g. a manual restart.
    oom_note = ""
    events = cgroup_oom_events() or {}
    count  = events.get('oom_kill') or 0
    prev   = int(db_get_meta('oom_kill_counter', 0) or 0)
    if count != prev:
        db_set_meta('oom_kill_counter', count)
    if count > prev:
        new_kills = count - prev
        db_set_meta('oom_kills_attributed',
                    int(db_get_meta('oom_kills_attributed', 0) or 0) + new_kills)
        oom_note = (f" The container cgroup recorded {new_kills} OOM kill(s) since the last "
                    f"boot — confirmed out-of-memory.")

    # Prefer the sampler's last reading (≤20s before death) over the last phase transition
    rss = marker.get('last_rss_mb') or marker.get('rss_mb', '?')
    msg = (f"Scan never finished — the process died during '{marker.get('phase', 'unknown phase')}' "
           f"(started {marker.get('started_at', '?')}, last observed rss {rss} MB)."
           f"{oom_note} "
           f"This usually means the container was killed mid-scan (out-of-memory) or restarted. "
           f"See /api/debug/report.")
    log.warning(f"Aborted scan detected (streak: {streak}): {msg}")
    try:
        db_save_audit(marker.get('trigger', 'unknown'), None, 'aborted', msg, {},
                      source=db_load_config().get('TORRENT_SOURCE', 'qbit'),
                      peak_rss_mb=marker.get('peak_rss_mb') or marker.get('last_rss_mb') or marker.get('rss_mb'))
    except Exception as e:
        log.warning(f"Could not record aborted audit run: {e}")
    return streak


# A startup scan refused because a root was missing or could not be listed waits
# this long before each retry (Phase 12, S03). The single 60 s retry below was
# written for a client still loading its session, which answers within seconds;
# an array or a network share still mounting takes minutes. And the watchdog
# starts after the startup audit and watches only the roots that exist then, so
# without these the next scan would be the scheduled one, hours later — while the
# longer wait also gives the watchdog a mounted root to watch.
_STARTUP_ROOT_RETRY_DELAYS = (60, 120, 300)
_ROOT_ANOMALY_CODES = frozenset({'root_missing', 'root_unlistable'})


def _startup_scan_failed():
    state = get_state()
    return (state.get('last_scan_status') == 'error'
            and _is_source_error_status(state.get('status_message', ''))), state


def _run_startup_audit():
    """Run the startup audit, retrying when a source is not ready yet.

    A connection error or a client anomaly retries once after 60 s (other
    containers may not be ready). A missing or unlistable root retries at 1, 2
    and 5 minutes. Only the last attempt records a failed run.
    """
    if not _torrent_source_configured(db_load_config()):
        log.info("Torrent source not configured, skipping startup audit.")
        return
    if try_start_scanning("startup"):
        run_audit_process("startup", persist_source_errors=False)
    failed, state = _startup_scan_failed()
    if not failed:
        return
    delays = (_STARTUP_ROOT_RETRY_DELAYS if state.get('anomaly_code') in _ROOT_ANOMALY_CODES
              else (60,))
    for attempt, delay in enumerate(delays, start=1):
        last = attempt == len(delays)
        log.warning("Startup audit failed (%s), retrying in %ds%s...",
                    state.get('anomaly_code') or 'connection error', delay,
                    ' before recording a failure' if last else '')
        time.sleep(delay)
        if try_start_scanning("startup"):
            run_audit_process("startup", persist_source_errors=last)
        failed, state = _startup_scan_failed()
        if not failed:
            return


def _startup_sequence():
    mp = memory_pressure()
    log.info(f"Memory at boot: rss={mp['rss_mb']} MB, "
             f"container limit={mp['container'].get('limit_mb')} MB, "
             f"host available={mp['host_available_mb']} MB, "
             f"cgroup oom_kill events={(mp['cgroup_oom_events'] or {}).get('oom_kill')}")
    streak = _handle_aborted_scan()
    if streak >= 2:
        # Crash-loop breaker: the last scans all died mid-run. Re-running the
        # startup audit on every boot would hammer the disk for hours and crash
        # again — surface the problem instead and wait for a manual scan.
        warn = (f"Automatic scans paused: the last {streak} scans were killed mid-run "
                f"(likely out-of-memory). Start a scan manually when ready; a completed "
                f"scan re-enables automatic scanning. See /api/debug/report for details.")
        log.warning(warn)
        set_state(status_message=warn, last_scan_status="error")
        return
    _run_startup_audit()
    start_watchdog()


def startup():
    # Use a lock file to ensure only one gunicorn worker runs the startup audit.
    # Both workers import the module and hit this code, but only the first one
    # to acquire the exclusive lock proceeds.
    lock_file = os.path.join(DATA_DIR, 'startup.lock')
    try:
        import fcntl
        with open(lock_file, 'w') as lf:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                log.info("Startup audit already running in another worker, skipping.")
                return
            _startup_sequence()
    except ImportError:
        # fcntl not available (Windows) — just run without locking
        _startup_sequence()

threading.Thread(target=startup, name='startup', daemon=True).start()

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route('/health')
def health_check():
    return jsonify({"status": "ok", "version": APP_VERSION}), 200


@app.route('/api/debug/report')
@require_auth
def debug_report():
    """Privacy-scrubbed diagnostic dump for bug reports — safe to paste publicly.

    No credentials; hosts/IPs/tokens redacted; media file and folder names
    replaced with stable short hashes.
    """
    report = build_debug_report(APP_VERSION)
    # In-memory job-store sizes (owned by this module) — gauges for the
    # "slow unbounded growth" suspects.
    report['app_gauges'] = {
        'release_jobs':         len(_release_jobs),
        'import_watches':       len(_import_watches),
        # Backfill runs retained (bounded by _GEN_JOBS_KEPT + one running) and
        # the result rows they hold between them.
        'generate_jobs':        len(_gen_jobs),
        'generate_job_results': sum(len(j.get('results') or []) for j in list(_gen_jobs.values())),
        # True while background scans are deferring to an active workflow
        # session — evidence for "why didn't the watchdog scan run yet"
        'workflow_active':      workflow_active(),
    }
    return jsonify(report)


# Field caps for a reported frontend error. A render error's message is one
# short sentence and the component chain a handful of names; anything longer is
# not worth a ring-buffer slot that a server-side line could have used.
_CLIENT_ERROR_CAPS = {'page': 40, 'name': 60, 'message': 500, 'where': 300}


@app.route('/api/debug/client_error', methods=['POST'])
@require_auth
def client_error():
    """One log line for a render error the frontend's error boundary caught.

    Without it a crash exists only in the browser that had it: a blank page on
    the user's side and nothing in `docker logs` or `/api/debug/report`. The
    report's sanitizer runs over this line like any other, so a path that ends
    up in a message is hashed there. Newlines are flattened here, because a
    newline in the message would start a forged line in `docker logs`.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('message'), str):
        return jsonify({'status': 'error', 'code': 'bad_request',
                        'message': 'message is required'}), 400
    fields = {}
    for key, cap in _CLIENT_ERROR_CAPS.items():
        value = data.get(key)
        value = ' '.join(value.split()) if isinstance(value, str) else ''
        fields[key] = value[:cap - 1] + '…' if len(value) > cap else value
    log.error("Frontend render error on page '%s': %s: %s%s",
              fields['page'] or '?', fields['name'] or 'Error', fields['message'],
              f" (in {fields['where']})" if fields['where'] else '')
    return jsonify({'status': 'ok'})


# The source report's counts the Last scan card reads. Notes and the failed
# instances' reasons stay out: a reason is a raw exception that can name a host
# (CR7), and the card has no use for one.
_SCAN_REPORT_KEYS = ('source', 'torrent_count', 'distinct_torrents', 'file_map_size',
                     'instances_ok', 'instances_total', 'listing_failures', 'listing_recovered',
                     'listing_unresolved', 'tracker_failures', 'incomplete_torrents',
                     'completion_unknown', 'partial')
_SCAN_WALK_KEYS = ('configured', 'exists', 'files', 'stat_errors', 'unlistable', 'vanished')


def _scan_report():
    """What the last scan could see, for the dashboard's Last scan card.

    R1 on the page: the scan has stored this since S03 and C2, and only the debug
    report read it, so a refused scan left the dashboard showing the previous
    one's numbers with nothing on it saying so. `last_run` is the newest run of
    any status — a refusal is `anomaly`, with `anomaly` saying why; `report` is
    the last scan that persisted, which is what every number on the page is.
    """
    rep = db_get_meta('last_source_report') or None
    out = {'report': None, 'anomaly': None, 'last_run': None, 'runs_30d': {}}
    if isinstance(rep, dict):
        report = {k: rep.get(k) for k in _SCAN_REPORT_KEYS}
        report['instances_failed'] = len(rep.get('instances_failed') or [])
        report['filesystem'] = {
            root: {k: (block or {}).get(k) for k in _SCAN_WALK_KEYS}
            for root, block in (rep.get('filesystem') or {}).items()}
        out['report'] = report
    runs = db_get_recent_runs(limit=1)
    if runs:
        r = runs[0]
        out['last_run'] = {k: r.get(k) for k in ('ran_at', 'trigger', 'status', 'duration_seconds',
                                                  'peak_rss_mb')}
        if r.get('status') != 'ok':
            out['last_run']['error_message'] = r.get('error_message')
        if r.get('status') == 'anomaly':
            a = db_get_meta('last_source_anomaly') or {}
            out['anomaly'] = {k: a.get(k) for k in ('at', 'trigger', 'code', 'message')}
    out['runs_30d'] = db_count_runs_since((datetime.now() - timedelta(days=30)).isoformat())
    return out


@app.route('/api/results')
@require_auth
def get_results():
    data = db_load_results()
    try:
        data['scan_report'] = _scan_report()
    except Exception as e:
        log.warning(f"Could not build the scan report: {e}")
        data['scan_report'] = None
    return jsonify(data)


@app.route('/api/library_map')
@require_auth
def get_library_map():
    """The dashboard's library map, as the last scan stored it (`audit.library_map_row`).

    Streamed through like `/api/files`. `[]` until the first scan that writes it.
    """
    return app.response_class(db_stream_file_results('library_map'), mimetype='application/json')


@app.route('/api/exclusion_suggestions')
@require_auth
def get_exclusion_suggestions():
    """Settings' exclusion suggestions from the last scan (`audit.exclusion_suggestions`),
    less what the config already answers (`pending_exclusion_suggestions`): a
    dismissed one, a rule already in the list, a preset already on. A small row,
    so it's loaded and filtered rather than streamed. `[]` before the first scan
    that writes it."""
    rows = db_load_file_results('exclusion_suggestions')
    return jsonify({'status': 'success',
                    'suggestions': pending_exclusion_suggestions(rows, db_load_config())})


def _map_folder_arg():
    """The `folder` a library-map detail asks about: library-relative, only ever compared."""
    rel = (request.args.get('folder') or '').strip()
    return rel if 0 < len(rel) <= 1024 and '\x00' not in rel else None


@app.route('/api/library_map/title')
@require_auth
def get_library_map_title():
    """The series or movie a library-map title is, for the map's detail strip (2026-11-10).

    Found by folder from the cached title list (`arr_title_for_folder`), so a
    hover costs no arr call while the cache is warm. Answers `found: true` with
    what the strip says; `found: false` when every instance answered and none
    holds the folder; `found: null` with the instances that didn't answer when
    it couldn't ask (R1); `configured: false` with no arr at all.
    """
    rel = _map_folder_arg()
    if rel is None:
        return jsonify({'error': 'folder required', 'code': 'folder_required'}), 400
    cfg = db_load_config()
    try:
        if not normalize_arr_connections(cfg):
            return jsonify({'found': False, 'configured': False})
    except ValueError:
        return jsonify({'found': None, 'unreachable': []})
    row, errors = arr_title_for_folder(cfg, rel)
    if row is None:
        if errors:
            return jsonify({'found': None, 'unreachable': [e.get('name') or e.get('service') for e in errors]})
        return jsonify({'found': False})
    return jsonify({
        'found':   True,
        'service': row.get('service'),
        'title':   row.get('title') or '',
        'year':    row.get('year'),
        'status':  row.get('status') or '',
        'network': row.get('network') or row.get('studio') or '',
        'seasons': row.get('season_count'),
        'runtime': row.get('runtime') or 0,
        'poster':  bool(row.get('poster')),
    })


@app.route('/api/library_map/poster')
@require_auth
def get_library_map_poster():
    """The poster of the series or movie a library-map title is, from its arr (2026-11-10).

    Fetched through auditorr because the arr wants its API key, which never
    reaches the browser. 404 when there's no match or no poster; the strip
    then draws the title's initials. Cached by the browser for a day, so a
    second look costs nothing; nothing is held here.
    """
    rel = _map_folder_arg()
    if rel is None:
        return jsonify({'error': 'folder required', 'code': 'folder_required'}), 400
    cfg = db_load_config()
    try:
        row, _ = arr_title_for_folder(cfg, rel)
    except ValueError:
        row = None
    got = fetch_arr_poster(cfg, row) if row else None
    if not got:
        return ('', 404)
    data, ctype = got
    resp = app.response_class(data, mimetype=ctype)
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    return resp


@app.route('/api/next_steps')
@require_auth
def get_next_steps():
    """Next steps page — prioritized workflows plus the (useless) prize layer.

    Summary data only: `latest_results` minus file lists, `audit_runs`, and the
    latest upload snapshot. Deliberately never touches `file_results` — this
    endpoint is polled and deserializing full file lists is the known RAM
    hotspot. Do not add it to `_is_heavy_mem_path`; it must never qualify.
    """
    cfg = db_load_config()
    lifetime_up = 0
    try:
        snap = db_get_latest_upload_snapshot() or {}
        lifetime_up = sum(
            (v or {}).get('uploaded', 0)
            for k, v in snap.items()
            if not k.startswith('_') and isinstance(v, dict)
        )
    except Exception as e:
        log.warning(f"Next steps: could not read upload snapshot: {e}")
    return jsonify(rounds.build_state(
        cfg, db_load_results(), db_get_recent_runs(),
        lifetime_uploaded=lifetime_up, progress=db_get_meta('ns_progress')))


@app.route('/api/files')
@require_auth
def get_files():
    tab = request.args.get('tab', '')
    if tab not in ('media', 'torrents'):
        return jsonify({"error": "tab must be 'media' or 'torrents'"}), 400
    # Stream the stored JSON straight through without parsing it — for 500K+
    # file libraries json.loads + jsonify here costs minutes of CPU and several
    # GB of RAM, and a request that slow can stall the whole UI.
    return app.response_class(db_stream_file_results(tab), mimetype='application/json')


@app.route('/api/progress')
@require_auth
def get_progress():
    return jsonify(get_state())


@app.route('/api/changes')
@require_auth
def get_changes():
    # Use audit_runs for timestamps (cheap — no blob data) and change_log for the pre-computed diff.
    # This avoids deserializing two 300MB+ audit snapshots on every request.
    ok_runs = [r for r in db_get_recent_runs(limit=10) if r['status'] == 'ok']
    if len(ok_runs) < 2:
        return jsonify({"changes": None, "message": "Not enough audit history yet."})
    curr_ran_at = ok_runs[0]['ran_at']
    prev_ran_at = ok_runs[1]['ran_at']
    entries = db_get_change_log(limit=1)
    diff = entries[0]['diff'] if (entries and entries[0]['ran_at'] == curr_ran_at) else None
    return jsonify({"changes": diff, "prev_ran_at": prev_ran_at, "curr_ran_at": curr_ran_at})


@app.route('/api/change_log')
@require_auth
def get_change_log():
    return jsonify({"entries": db_get_change_log()})


@app.route('/api/audit_history')
@require_auth
def get_audit_history():
    return jsonify({"runs": db_get_recent_runs()})


@app.route('/api/clear_history', methods=['POST'])
@require_auth
def clear_history():
    """Delete all audit run history and snapshots from SQLite and reset history stats."""
    db_clear_audit_history()
    db_save_history({"hourly_stats": [], "daily_stats": []})
    # Also clear the dashboard history chart from results
    curr = db_load_results()
    if curr.get('dashboard'):
        curr['dashboard']['history_chart'] = []
        curr['dashboard']['trend'] = None
        db_save_results(curr)
    return jsonify({"status": "success"})


@app.route('/api/start_scan', methods=['POST'])
@require_auth
def start_scan():
    if try_start_scanning("manual"):
        threading.Thread(target=run_audit_process, args=("manual",), daemon=True).start()
    return jsonify({"status": "started"})


@app.route('/api/config', methods=['GET', 'POST'])
@require_auth
def handle_config():
    if request.method == 'POST':
        data = request.json
        if not data:
            return jsonify({"status": "error", "message": "No data"}), 400

        errors = validate_config(data)
        if errors:
            return jsonify({"status": "error", "message": errors[0]}), 400

        warnings = []
        for key, label in [('MEDIA_PATH','Media Path'), ('LOCAL_PATH','Local Torrent Path')]:
            p = str(data.get(key, ''))
            if p and not os.path.exists(p):
                warnings.append(f"{label} '{p}' does not exist inside the container")
        # A warning, not an error: an install that has held a schemeless URL for
        # months still saves, and still gets told. Blocking here would lock it out
        # of every unrelated setting on the page.
        for key, label in API_URL_KEYS:
            if key in data:
                problem = url_problem(label, data.get(key))
                if problem:
                    warnings.append(problem)
        # CLEANUP C8's optional half (decision 4 (b), Phase 14): a hand-typed path
        # carrying `[` is a character class and matches nothing. Said, never
        # refused, and never rewritten — existing rules are not migrated (R4).
        for pattern in data.get('EXCLUSION_PATTERNS') or []:
            if isinstance(pattern, str) and reads_bracket_as_glob(pattern):
                shown = pattern if len(pattern) <= 90 else pattern[:87] + '…'
                warnings.append(
                    f"Exclusion pattern “{shown}” is read as a glob, where “[” starts a character "
                    f"class, so it matches nothing with that name. To match the path exactly, "
                    f"put literal: in front of it.")
        try:
            existing = db_load_config()
            new_conf = {
                'TORRENT_SOURCE':     str(data.get('TORRENT_SOURCE', existing.get('TORRENT_SOURCE', 'qbit'))),
                'QB_HOST':            str(data.get('QB_HOST', '')),
                'QB_USER':            str(data.get('QB_USER', '')),
                'QB_PASS':            str(data['QB_PASS']) if data.get('QB_PASS') else existing.get('QB_PASS',''),
                'QUI_HOST':           str(data.get('QUI_HOST', '')),
                'QUI_API_KEY':        str(data['QUI_API_KEY']) if data.get('QUI_API_KEY') else existing.get('QUI_API_KEY', ''),
                # This dict is a full replacement, and most string keys above
                # default to '' — safe only because Config.jsx always sends them.
                # These fall back to the stored value instead, so a save from a
                # client that doesn't know the keys (a browser holding a stale
                # bundle, most likely) leaves them alone rather than silently
                # clearing someone's proxy URLs.
                'QB_EXTERNAL_URL':    str(data.get('QB_EXTERNAL_URL',    existing.get('QB_EXTERNAL_URL', ''))),
                'QUI_EXTERNAL_URL':   str(data.get('QUI_EXTERNAL_URL',   existing.get('QUI_EXTERNAL_URL', ''))),
                'ALLOW_CLIENT_DELETE': bool(data.get('ALLOW_CLIENT_DELETE', existing.get('ALLOW_CLIENT_DELETE', False))),
                'MEDIA_PATH':         str(data.get('MEDIA_PATH', '')),
                'REMOTE_PATH':        str(data.get('REMOTE_PATH', '')),
                'LOCAL_PATH':         str(data.get('LOCAL_PATH', '')),
                'WATCHDOG_ENABLED':   bool(data.get('WATCHDOG_ENABLED', True)),
                'WATCHDOG_COOLDOWN':  int(data.get('WATCHDOG_COOLDOWN', 60)),
                'SCHEDULED_INTERVAL': int(data.get('SCHEDULED_INTERVAL', 360)),
                'OR_RATIO':           float(data.get('OR_RATIO',  0.01)),
                'NI_RATIO':           float(data.get('NI_RATIO',  0.01)),
                'DUP_RATIO':          float(data.get('DUP_RATIO', 0.01)),
                **{k: float(data.get(k, existing.get(k, DEFAULT_CONFIG[k])))
                   for k in SCORE_WEIGHT_KEYS},
                'EXCLUSION_PATTERNS':           [p for p in data.get('EXCLUSION_PATTERNS', []) if isinstance(p, str)],
                'DISC_RIP_EXCLUSION_PRESETS': normalize_disc_rip_presets(
                    data.get('DISC_RIP_EXCLUSION_PRESETS', [])
                ),
                'MEDIA_SERVER_EXCLUSION_PRESETS': normalize_media_server_presets(
                    data.get('MEDIA_SERVER_EXCLUSION_PRESETS', [])
                ),
                'EXCLUSION_HIDE_FROM_EXPLORER': bool(data.get('EXCLUSION_HIDE_FROM_EXPLORER', False)),
                # Falls back to the stored list, like the link addresses above:
                # a save from a bundle that predates it keeps every dismissal.
                'EXCLUSION_SUGGESTIONS_DISMISSED': [
                    s for s in data.get('EXCLUSION_SUGGESTIONS_DISMISSED',
                                        existing.get('EXCLUSION_SUGGESTIONS_DISMISSED', []))
                    if isinstance(s, str)],
                'SONARR_URL':         str(data.get('SONARR_URL', '')),
                'SONARR_API_KEY':     str(data['SONARR_API_KEY']) if data.get('SONARR_API_KEY') else existing.get('SONARR_API_KEY', ''),
                'RADARR_URL':         str(data.get('RADARR_URL', '')),
                'RADARR_API_KEY':     str(data['RADARR_API_KEY']) if data.get('RADARR_API_KEY') else existing.get('RADARR_API_KEY', ''),
                'SONARR_EXTERNAL_URL': str(data.get('SONARR_EXTERNAL_URL', existing.get('SONARR_EXTERNAL_URL', ''))),
                'RADARR_EXTERNAL_URL': str(data.get('RADARR_EXTERNAL_URL', existing.get('RADARR_EXTERNAL_URL', ''))),
                'SONARR_REMOTE_PATH': str(data.get('SONARR_REMOTE_PATH', '')),
                'RADARR_REMOTE_PATH': str(data.get('RADARR_REMOTE_PATH', '')),
                'ARR_CONNECTIONS':    _merge_arr_connection_secrets(
                    data.get('ARR_CONNECTIONS', existing.get('ARR_CONNECTIONS', [])),
                    existing.get('ARR_CONNECTIONS', []),
                ),
                'ACQUIRE_DOWNLOAD_FROM': [s for s in data.get('ACQUIRE_DOWNLOAD_FROM', existing.get('ACQUIRE_DOWNLOAD_FROM', [])) if isinstance(s, str)],
                'ACQUIRE_SEEDING_ON':    [s for s in data.get('ACQUIRE_SEEDING_ON',    existing.get('ACQUIRE_SEEDING_ON',    [])) if isinstance(s, str)],
                # Prune's keys (PRUNE). Each falls back to the stored value, as
                # the link addresses do: a save from a bundle that predates them
                # must not switch Prune off or forget whose plays count.
                **_prune_config(data, existing),
            }
        except (ValueError, TypeError) as e:
            return jsonify({"status": "error", "message": f"Invalid value: {e}"}), 400
        db_save_config(new_conf)
        threading.Thread(target=restart_watchdog, daemon=True).start()

        # Recompute health metrics immediately using existing scan results
        # so threshold changes are reflected on the dashboard without a full rescan.
        # Skip for very large libraries — deserializing both full file lists costs
        # multiple GB of RAM; the new thresholds apply on the next audit instead.
        try:
            stored_count = sum(
                (db_get_meta(f'file_results_{tab}_stats') or {}).get('count', 0)
                for tab in ('media', 'torrents')
            )
            if stored_count > 200_000:
                log.info(f"Skipping immediate health recompute ({stored_count} files stored) — "
                         f"new thresholds apply on the next audit.")
            else:
                # Pinned: this reads three rows and then **writes a dashboard
                # back**, so a read that straddled a publish would persist a
                # health score computed from half of one scan and half of
                # another (S04). One read transaction; no copy.
                with db_read_snapshot() as snap:
                    curr         = db_load_results(conn=snap)
                    media_files  = db_load_file_results('media', conn=snap)
                    torrent_files = db_load_file_results('torrents', conn=snap)
                if media_files and torrent_files:
                    prev = (((curr.get('dashboard') or {}).get('current') or {})
                            .get('details') or {})
                    extras = {k: prev[k] for k in SCAN_ONLY_DETAILS if k in prev}
                    # The badge's number, under the rules just saved — the page
                    # applies the current rules too, and the lists are in hand.
                    extras['dedupe_group_count'] = dedupe_group_count(
                        torrent_files, media_files, new_conf)
                    new_dashboard = process_health_metrics(
                        media_files, torrent_files, new_conf, update_history=False,
                        extra_details=extras)
                    # cross_seed_stats is added by the audit, not process_health_metrics —
                    # recompute it here so the config-save dashboard refresh doesn't drop
                    # the Cross-Seed Effectiveness / Tracker Leaderboard panels.
                    cs_stats = _compute_cross_seed_stats(media_files, curr.get('tracker_aliases'))
                    if cs_stats:
                        new_dashboard['cross_seed_stats'] = cs_stats
                    curr['dashboard'] = new_dashboard
                    db_save_results(curr)
        except Exception as e:
            log.warning(f"Could not recompute health metrics after config save: {e}")

        return jsonify({"status": "success", "warnings": warnings})

    cfg = db_load_config()
    if cfg.get('QB_PASS'):
        cfg['QB_PASS'] = '__stored__'
    if cfg.get('QUI_API_KEY'):
        cfg['QUI_API_KEY'] = '__stored__'
    if cfg.get('SONARR_API_KEY'):
        cfg['SONARR_API_KEY'] = '__stored__'
    if cfg.get('RADARR_API_KEY'):
        cfg['RADARR_API_KEY'] = '__stored__'
    if isinstance(cfg.get('ARR_CONNECTIONS'), list):
        cfg['ARR_CONNECTIONS'] = [
            {**c, 'api_key': '__stored__'} if c.get('api_key') else c
            for c in cfg['ARR_CONNECTIONS']
        ]
    for key in ('PLEX_TOKEN', 'TAUTULLI_API_KEY'):
        if cfg.get(key):
            cfg[key] = '__stored__'
    return jsonify(cfg)


def _prune_config(data, existing):
    """Prune's config keys from a POST, each falling back to the stored value.

    A secret arrives blank or as `__stored__` when the page didn't change it, so
    either keeps the stored one. `PRUNE_WATCH_USERS` is None (everyone) or a list
    of account ids as strings. A tracker rule is its seed-time minimum alone, and
    a tracker without one isn't stored: whose upload counts is picked on the
    Prune page (P13), so a `counts` a stale page sends is dropped."""
    def text(key):
        return str(data.get(key, existing.get(key, DEFAULT_CONFIG[key])) or '').strip()

    def secret(key):
        val = data.get(key)
        if val and val != '__stored__':
            return str(val).strip()
        return existing.get(key, '')
    users = data.get('PRUNE_WATCH_USERS', existing.get('PRUNE_WATCH_USERS'))
    if isinstance(users, list):
        users = [str(u) for u in users if isinstance(u, (str, int)) and not isinstance(u, bool)]
    else:
        users = None
    rules_in = data.get('PRUNE_TRACKER_RULES', existing.get('PRUNE_TRACKER_RULES') or {})
    rules = {}
    if isinstance(rules_in, dict):
        for name, rule in rules_in.items():
            if isinstance(name, str) and isinstance(rule, dict):
                days = int(rule.get('min_seed_days') or 0)
                if days > 0:
                    rules[name] = {'min_seed_days': days}
    return {
        'PLEX_URL':          text('PLEX_URL'),
        'PLEX_TOKEN':        secret('PLEX_TOKEN'),
        'PLEX_PATH':         text('PLEX_PATH'),
        'PLEX_LOCAL_PATH':   text('PLEX_LOCAL_PATH'),
        'TAUTULLI_URL':      text('TAUTULLI_URL'),
        'TAUTULLI_API_KEY':  secret('TAUTULLI_API_KEY'),
        'PRUNE_WATCH_USERS': users,
        'PRUNE_TRACKER_RULES': rules,
        'PRUNE_KEEP_LABEL':  text('PRUNE_KEEP_LABEL'),
        'PRUNE_KEEP_TAG':    text('PRUNE_KEEP_TAG'),
        'ALLOW_LIBRARY_DELETE': bool(data.get('ALLOW_LIBRARY_DELETE',
                                              existing.get('ALLOW_LIBRARY_DELETE', False))),
    }


def _merge_arr_connection_secrets(incoming, existing):
    existing_by_id = {
        str(c.get('id')): c
        for c in existing
        if isinstance(c, dict) and c.get('id')
    } if isinstance(existing, list) else {}
    merged = []
    if not isinstance(incoming, list):
        return []
    for raw in incoming:
        if not isinstance(raw, dict):
            continue
        conn = dict(raw)
        if conn.get('api_key') == '__stored__' or not conn.get('api_key'):
            old = existing_by_id.get(str(conn.get('id')))
            if old and old.get('api_key'):
                conn['api_key'] = old['api_key']
        merged.append(conn)
    return merged


@app.route('/api/test_connection', methods=['POST'])
@require_auth
def test_connection():
    data = request.json or {}
    # If password fields are blank, fall back to stored values for live testing
    existing = db_load_config()
    if not data.get('QB_PASS') and data.get('TORRENT_SOURCE', 'qbit') == 'qbit':
        data = {**data, 'QB_PASS': existing.get('QB_PASS', '')}
    if not data.get('QUI_API_KEY') and data.get('TORRENT_SOURCE') == 'qui':
        data = {**data, 'QUI_API_KEY': existing.get('QUI_API_KEY', '')}

    result = {}

    def _connect():
        result.update(sources.test_connection(data))

    t = threading.Thread(target=_connect, daemon=True)
    t.start()
    t.join(timeout=10)

    if t.is_alive():
        return jsonify({"status": "error", "message": "Connection timed out"}), 400
    elif result.get('ok'):
        try:
            curr = db_load_results()
            if _is_source_error_status(curr.get('status', '')):
                curr['status'] = 'ok'
                db_save_results(curr)
        except Exception:
            pass
        resp = {"status": "success"}
        if result.get('version'):
            resp['version'] = result['version']
        if result.get('instances') is not None:
            resp['instances'] = result['instances']
        if result.get('eligible_count') is not None:
            resp['eligible_count'] = result['eligible_count']
        if result.get('skipped') is not None:
            resp['skipped'] = result['skipped']
        return jsonify(resp)
    else:
        return jsonify({"status": "error", "message": result.get('error', 'Unknown error')}), 400


@app.route('/api/source_info')
@require_auth
def source_info():
    cfg = db_load_config()
    result = {}
    def _fetch():
        try:
            result.update(sources.connection_info(cfg))
        except Exception as e:
            result['error'] = str(e)
    t = threading.Thread(target=_fetch, daemon=True); t.start(); t.join(timeout=12)
    if t.is_alive():
        return jsonify({'error': 'Connection timed out'}), 400
    if 'error' in result:
        return jsonify({'error': result['error']}), 400
    return jsonify(result)


@app.route('/api/source_save_path', methods=['POST'])
@require_auth
def source_save_path():
    data = request.json or {}
    existing = db_load_config()
    # Fall back to stored credentials when the caller sends a blank password
    if not data.get('QB_PASS') and data.get('TORRENT_SOURCE', 'qbit') == 'qbit':
        data = {**data, 'QB_PASS': existing.get('QB_PASS', '')}
    if not data.get('QUI_API_KEY') and data.get('TORRENT_SOURCE') == 'qui':
        data = {**data, 'QUI_API_KEY': existing.get('QUI_API_KEY', '')}
    result = {}
    def _fetch():
        try:
            result.update(sources.fetch_save_path_hint(data))
        except Exception as e:
            result['error'] = str(e)
    t = threading.Thread(target=_fetch, daemon=True); t.start(); t.join(timeout=12)
    if t.is_alive():
        return jsonify({'error': 'Connection timed out'}), 400
    if 'error' in result:
        return jsonify({'error': result['error']}), 400
    return jsonify(result)


@app.route('/api/browse_data')
@require_auth
def browse_data():
    base = '/data'
    if not os.path.isdir(base):
        return jsonify({'dirs': [], 'missing': True})
    try:
        dirs = sorted([
            d for d in os.listdir(base)
            if os.path.isdir(os.path.join(base, d))
        ])
        return jsonify({'dirs': dirs, 'missing': False})
    except Exception as e:
        return jsonify({'dirs': [], 'missing': True, 'error': str(e)})


@app.route('/api/test_paths', methods=['POST'])
@require_auth
def test_paths():
    data = request.json or {}
    results = {}
    for key in ('MEDIA_PATH', 'LOCAL_PATH'):
        path = data.get(key, '')
        if not path:
            results[key] = {'ok': False, 'message': 'Path is empty'}
        elif os.path.exists(path):
            results[key] = {'ok': True, 'message': 'Path exists'}
        else:
            results[key] = {'ok': False, 'message': f'{path} does not exist inside the container'}
    return jsonify({
        'media_path': results.get('MEDIA_PATH'),
        'local_path':  results.get('LOCAL_PATH'),
    })


@app.route('/api/test_sonarr', methods=['POST'])
@require_auth
def test_sonarr():
    data = request.json or {}
    existing = db_load_config()
    url     = data.get('url', '')     or existing.get('SONARR_URL', '')
    api_key = data.get('api_key', '') or existing.get('SONARR_API_KEY', '')
    ok, msg = _test_arr_connection(url, api_key)
    if ok:
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": msg}), 400


@app.route('/api/test_radarr', methods=['POST'])
@require_auth
def test_radarr():
    data = request.json or {}
    existing = db_load_config()
    url     = data.get('url', '')     or existing.get('RADARR_URL', '')
    api_key = data.get('api_key', '') or existing.get('RADARR_API_KEY', '')
    ok, msg = _test_arr_connection(url, api_key)
    if ok:
        return jsonify({"status": "success"})
    return jsonify({"status": "error", "message": msg}), 400


@app.route('/api/test_arr_connections', methods=['POST'])
@require_auth
def test_arr_connections_route():
    data = request.json or {}
    existing = db_load_config()
    cfg = {**existing}

    for key in (
        'SONARR_URL', 'SONARR_API_KEY', 'SONARR_REMOTE_PATH',
        'RADARR_URL', 'RADARR_API_KEY', 'RADARR_REMOTE_PATH',
    ):
        if data.get(key):
            cfg[key] = data[key]

    if 'ARR_CONNECTIONS' in data:
        cfg['ARR_CONNECTIONS'] = _merge_arr_connection_secrets(
            data.get('ARR_CONNECTIONS', []),
            existing.get('ARR_CONNECTIONS', []),
        )

    try:
        result = test_arr_connections(cfg)
    except ValueError as e:
        return jsonify({
            "status": "error",
            "ok": False,
            "message": str(e),
            "connection_count": 0,
            "connections": [],
        })
    if result['connection_count'] == 0:
        result['message'] = 'No Sonarr/Radarr connections configured'
    return jsonify({
        "status": "success" if result.get('ok') else "error",
        **result,
    })


# ---------------------------------------------------------------------------
# Cleanup — the orphan working set, its states, and the live re-verify (C3)
# ---------------------------------------------------------------------------

# Past this many torrents that *could* claim a selected path, the re-verify
# refuses (409 `selection_too_broad`) rather than issue that many per-torrent
# file listings inside one request. An orphan has no torrent by definition, so
# on a healthy library the count is zero; it climbs only where a client exposes
# no `content_path`, or a torrent is still downloading, under the save paths the
# selection sits in. The same bound Trumped's pre-filter uses, for the same
# reason: both backends list a torrent's files one call at a time.
_CLEANUP_VERIFY_BOUND = 150


class _CleanupRefusal(Exception):
    """A script that must not be built, with the reason as a response — Cleanup's
    delete script, and since Phase 10 the Dedupe script's selection refusals."""

    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra

    def response(self):
        return jsonify({"status": "error", "code": self.code,
                        "message": self.message, **self.extra}), self.status


# Every comparison in the re-verify goes through this on both sides, so a Windows
# test path, a trailing slash on `LOCAL_PATH` and a client that joins with a
# doubled separator all compare equal. One spelling app-wide (CR14).
_norm_abs = sources.norm_abs


def _cleanup_paths(rec):
    """Every torrent-tree path of one Cleanup record — its own, then `other_paths`.

    A record is an **inode** (C5): `_assemble_records` emits one per inode and
    stamps the inode's other torrent-tree paths on orphans only. A leftover
    record (C17) lists the inode's leftover links and never its claimed path.
    Relative and posix, the spelling `other_paths` is stored in.
    """
    return [str(rec.get('path') or '').replace('\\', '/')] + list(rec.get('other_paths') or [])


def _cleanup_state(rec):
    """What survives deleting every path of this orphan (CLEANUP §5.3, corrected).

    In precedence order — **an unknown never renders as safe**, TR3's ordering
    for TR3's reason:

    * `unverified` — the scan could not ask about this file (a failed instance
      on a scan the manual override persisted, or a failed listing whose disk
      fallback found nothing under its save path). It may be a live torrent's.
    * `torrent_copy` — a leftover link (C17): a torrent claims these bytes at
      another path, which is never one of this row's. Deleting is lossless and
      frees nothing, and it stops hardlink-counting tools reading the leftover
      as a library copy.
    * `library_copy` — a hardlink to the inode sits in `MEDIA_PATH`. Deleting
      is lossless and frees nothing.
    * `linked_elsewhere` — `nlink` exceeds the torrent-tree paths this row
      lists: a link outside both trees (a manual hardlink, a snapshot, a second
      library root auditorr is not configured for), or a sibling path that is
      excluded and so never listed. Lossless, frees nothing.
    * `last_copy` — nothing else is known to hold these bytes.

    **`cross_seed` is not a state**, which is the correction to §5.3: an orphan
    at two torrent-tree paths with no library copy is still the last copy of
    those bytes, and deleting both destroys it. Being cross-seeded is a fact
    about the row (`paths`), not about safety.

    A record with no `nlink` stamp — a failed stat, or a database whose last
    audit predates the field — has no evidence of another link, so it falls
    through to `last_copy`. Absence never produces the least alarming state.
    """
    if rec.get('unverified'):
        return 'unverified'
    if rec.get('leftover'):
        return 'torrent_copy'
    if rec.get('imported') or rec.get('linked_paths'):
        return 'library_copy'
    nlink = rec.get('nlink')
    if isinstance(nlink, int) and not isinstance(nlink, bool) and nlink > len(_cleanup_paths(rec)):
        return 'linked_elsewhere'
    return 'last_copy'


def _cleanup_details(conn=None):
    try:
        return ((db_load_results(conn=conn) or {}).get('dashboard') or {}) \
            .get('current', {}).get('details') or {}
    except Exception:
        return {}


def _cleanup_records(folders_out=None):
    """(cleanup records, excluded_count) — the compact row, or the full list filtered.

    The audit persists a compact `cleanup` row (`audit.cleanup_working_set`:
    non-excluded orphans, then the leftover links riding their carriers' records,
    C17) so neither this page nor the delete script deserializes the full
    torrent list to read the ~1% it acts on (C10 — Triage's v1.7.0 fix, same
    shape). A database whose last audit predates the row falls back to the full
    list until the next scan, through the same function.

    **Excluded orphans do not ride the compact row; their count rides the
    audit's details** (`orphaned_excluded_count`). The row is the working set
    and nothing on the page acts on an excluded file, while an install that has
    excluded a large folder of orphans would otherwise carry all of it in the
    row just to produce one integer. `None` where the details predate the key.

    Filesystem tombstones and OS/NAS clutter (C24) are dropped here as well as at
    the walk, for Dedupe's reason: records from a scan that predates an always-on
    rule can still carry one as `excluded: False`, and `rm` on a tombstone frees
    nothing.

    `folders_out`, a dict, receives the folders beside the files from the same
    snapshot: `unchecked` (C26) and `empty` (C27).
    """
    # Pinned: the row and the count beside it come from two rows, and the
    # fallback reads a third. One generation or none (S04).
    with db_read_snapshot() as snap:
        if db_has_file_results('cleanup', conn=snap):
            records = db_load_file_results('cleanup', conn=snap)
            excluded = _cleanup_details(conn=snap).get('orphaned_excluded_count')
        else:
            full = db_load_file_results('torrents', conn=snap)
            records = cleanup_working_set(full)
            excluded = sum(1 for f in full if f.get('status') == 'Orphaned' and f.get('excluded'))
            del full
        if folders_out is not None:
            # The folders beside the files (C26), from the same generation. A
            # scan from before the row has none, and says nothing.
            details = _cleanup_details(conn=snap)
            rows = (db_load_file_results('cleanup_folders', conn=snap)
                    if db_has_file_results('cleanup_folders', conn=snap) else [])
            folders_out['unchecked'] = {
                'count':   int(details.get('cleanup_unchecked_count') or 0),
                'folders': [r['path'] for r in rows if r.get('kind') == 'unchecked'],
            }
            # C27. `unknown`: the client's categories didn't load, so no folder
            # was offered. Absent on a scan from before the row: say nothing.
            folders_out['empty'] = {
                'count':   int(details.get('empty_folder_count') or 0),
                'unknown': details.get('empty_folders_unknown') is True,
                'folders': [{'path': r['path'], 'mtime': r.get('mtime')}
                            for r in rows if r.get('kind') == 'empty'],
            }
    return [r for r in records if not is_always_excluded_path(r.get('path'))], excluded


def _cleanup_claim_candidates(rows, wanted_abs, remote, local):
    """The live torrents that could claim any selected path — and only those.

    A torrent claims its listing joined on `save_path`, the incomplete spellings
    of an unfinished payload, or whatever its disk fallback finds at
    `save_path/name` and `content_path` (`sources.torrent_claimed_paths`). So a
    torrent is a candidate when:

    * its `save_path/name` or its `content_path` **is** a selected path, is one
      without the `.!qB` suffix, or **contains** one; or
    * it exposes no `content_path`, or is not known to be complete, and its
      `save_path` contains one — without `content_path` a listing's names are
      not bounded to the torrent's own folder, and an unfinished payload's
      final paths need not sit under its name; or
    * its part file (`save_path/.<hash>.parts`, C18) is a selected path. That
      sits beside the payload rather than under it, so neither rule above
      reaches it for a finished torrent.

    Selected paths are expanded into the set of their ancestors once, so this is
    one pass over the listing with set lookups, not a product of the two.

    Both sides are compared in NFC (`sources.nfc`, CLEANUP C25): the selection
    is the disk's spelling and the rows are the client's, and a torrent whose
    accented folder the two spell differently was no candidate, so its claim on
    a selected file was never checked.

    Deliberately **not** `_trump_candidates`, which answers a different question
    (which torrents can share a file with *each other*).
    """
    nfc = sources.nfc
    suffix = sources.INCOMPLETE_SUFFIX
    wanted_abs = {nfc(a) for a in wanted_abs}
    exact = wanted_abs | {a[:-len(suffix)] for a in wanted_abs if a.endswith(suffix)}
    ancestors = set()
    for a in wanted_abs:
        d = posixpath.dirname(a)
        while d and d not in ancestors:
            ancestors.add(d)
            parent = posixpath.dirname(d)
            if parent == d:
                break
            d = parent
    out = []
    for r in rows:
        sp = nfc(_norm_abs(sources.remap_path(r.get('save_path') or '', remote, local)))
        name = r.get('name') or ''
        cp_raw = r.get('content_path') or ''
        cp = nfc(_norm_abs(sources.remap_path(cp_raw, remote, local))) if cp_raw else ''
        root = nfc(_norm_abs(f'{sp}/{name}')) if sp and name else ''
        if any(x and (x in exact or x in ancestors) for x in (root, cp)):
            out.append(r)
            continue
        if sp and _norm_abs(sources.part_file_path(sp, r.get('hash'))) in exact:
            out.append(r)
            continue
        complete = sources.torrent_complete(r.get('progress'), r.get('completion_on'))
        if (not cp or complete is not True) and (not sp or sp in ancestors):
            out.append(r)
    return out


def _cleanup_row_claims(row, client_paths, remote, local):
    """Paths one live torrent claims, by the audit's own rule.

    `fetch_torrent_file_paths` answers **client-side, unremapped** paths — both
    backends join the client's raw `save_path` and neither applies
    `REMOTE_PATH` → `LOCAL_PATH` (Phase 7 checked both). The claim rule wants the
    listing's names relative to that save path, so the prefix comes off here and
    the remap happens exactly once, on `save_path` and `content_path`, inside
    the shared rule. A path outside the torrent's save path is remapped and
    claimed as it stands.

    **`[]` is treated like `None`** — a torrent that lists no files is not
    evidence that nothing sits at its roots, and routing it through the disk
    fallback can only claim more. It is also what the audit itself does on qui.

    The torrent's part file (C18) is claimed whatever the listing said. The
    shared rule looks for one only where the audit could know to, and this
    answer is compared against the selection alone, so over-claiming here can
    only keep a file out of the script.
    """
    sp_client = row.get('save_path') or ''
    save_path = sources.remap_path(sp_client, remote, local)
    cp_client = row.get('content_path') or ''
    content_path = sources.remap_path(cp_client, remote, local) if cp_client else ''
    complete = sources.torrent_complete(row.get('progress'), row.get('completion_on'))
    names, extra = None, []
    if client_paths:
        prefix = str(sp_client).replace('\\', '/').rstrip('/') + '/'
        names = []
        for cp in client_paths:
            c = str(cp).replace('\\', '/')
            if not sp_client:
                names.append(c)
            elif c.startswith(prefix):
                names.append(c[len(prefix):])
            else:
                extra.append(sources.remap_path(c, remote, local))
    part = sources.part_file_path(save_path, row.get('hash'))
    return sources.torrent_claimed_paths(
        save_path, row.get('name') or '', content_path, names, complete) \
        + extra + ([part] if part else [])


_CLEANUP_LANDMARKS = 5


def _cleanup_landmarks(rows, remote, local):
    """Top-level entries of the torrent folder that live torrents hold (CLEANUP C20).

    The script's working-directory guard needs names a finished run leaves in
    place, and the selection supplies them only where something sits above a
    release folder. With no category folder (a common
    layout), a release folder is one segment deep and its parent is the torrent
    folder itself, so no guard was emitted at all (CODE_REVIEW_2026-09-27 CR5).

    A complete torrent's payload is on disk under its `save_path/name`, and the
    script never deletes a file a live torrent claims (the re-verify dropped any
    it selected) or prunes a folder holding one. So the first segment of that
    root, relative to `LOCAL_PATH`, is there before the run and after it: a
    category folder, or on a flat layout the torrent's own folder or file.
    A few, so one torrent whose files were moved by hand cannot fail the guard.
    ASCII names first: these are the client's spelling, tested on disk with
    `[ -e ]`, and an accented one may be stored in the other Unicode form (C25).
    """
    base = _norm_abs(local)
    found = set()
    for r in rows:
        if sources.torrent_complete(r.get('progress'), r.get('completion_on')) is not True:
            continue
        sp = _norm_abs(sources.remap_path(r.get('save_path') or '', remote, local))
        name = r.get('name') or ''
        root = _norm_abs(f'{sp}/{name}') if sp and name else ''
        if base and root.startswith(base.rstrip('/') + '/'):
            top = root[len(base.rstrip('/')) + 1:].split('/')[0]
            if top not in ('', '.', '..'):
                found.add(top)
    return sorted(found, key=lambda t: (not t.isascii(), t))[:_CLEANUP_LANDMARKS]


def _cleanup_live_claims(cfg, rel_paths, seen=None):
    """The selected paths a live torrent claims **right now** (CLEANUP C3 + C4c).

    `seen`, a dict, receives the live listing as `rows`, for the script's
    working-directory guard (`_cleanup_landmarks`).

    The fact a delete script rests on — *no torrent claims this file* — is the
    one fact the script cannot check: it runs on the host, often on another
    machine, with no client credentials, by construction. So the last honest
    verification point is here, server-side, immediately before the script is
    built. In the window since the audit a cross-seed script can inject a
    torrent for exactly these files, a torrent can be re-added and rechecked, or
    one added during the walk can land (C4c, the race no snapshot can close).

    Raises `_CleanupRefusal` instead of answering partially:

    * the client unreachable → 502 `client_unreachable`;
    * any instance failed → 502 `instances_unavailable`. A torrent on the
      instance that did not answer is invisible, not absent — the same reading
      Trumped takes of `list_torrents`, which refuses a partial listing;
    * more candidates than `_CLEANUP_VERIFY_BOUND` → 409 `selection_too_broad`.
      Never a script emitted unverified, never a check silently narrowed.

    Logs counts only: the log ring reaches `/api/debug/report`.
    """
    remote, local = cfg.get('REMOTE_PATH', ''), cfg.get('LOCAL_PATH', '')
    base = _norm_abs(local)
    # Keyed in NFC (C25): the selection is the disk's spelling, the listings
    # the client's.
    abs_of = {p: sources.nfc(_norm_abs(f'{base}/{p}')) for p in rel_paths}
    wanted = set(abs_of.values())
    unreachable = ("Could not reach your torrent client to check the selection just before "
                   "building the script, so no script was built. A torrent added since the last "
                   "scan could be using these files — try again once the client answers.")
    try:
        rows, report = sources.list_torrents_detailed(cfg)
    except Exception as e:
        log.warning("Cleanup: no delete script — the torrent client could not be listed (%s)",
                    type(e).__name__)
        raise _CleanupRefusal(502, 'client_unreachable', unreachable)
    failed = (report or {}).get('instances_failed') or []
    if failed:
        total = (report or {}).get('instances_total', '?')
        names = ', '.join(str(f.get('name', '?')) for f in failed[:3])
        log.warning("Cleanup: no delete script — %d of %s client instance(s) did not answer",
                    len(failed), total)
        raise _CleanupRefusal(
            502, 'instances_unavailable',
            f"{len(failed)} of {total} torrent-client instance(s) did not answer ({names}), so no "
            f"script was built — a torrent on an instance that did not answer could be using "
            f"these files.")
    if seen is not None:
        seen['rows'] = rows
    if not wanted:
        return set()        # folders only (C27): the listing is all they need
    candidates = _cleanup_claim_candidates(rows, wanted, remote, local)
    if len(candidates) > _CLEANUP_VERIFY_BOUND:
        log.warning("Cleanup: no delete script — %d torrents could claim the selection (bound %d)",
                    len(candidates), _CLEANUP_VERIFY_BOUND)
        raise _CleanupRefusal(
            409, 'selection_too_broad',
            f"Checking this selection would mean reading the file lists of {len(candidates)} "
            f"torrents, past the limit of {_CLEANUP_VERIFY_BOUND}. Select fewer folders at a time.",
            candidates=len(candidates), bound=_CLEANUP_VERIFY_BOUND)
    if not candidates:
        return set()
    try:
        listings = sources.fetch_torrent_file_paths(cfg, candidates) or {}
    except Exception as e:
        log.warning("Cleanup: no delete script — torrent file listings failed (%s)",
                    type(e).__name__)
        raise _CleanupRefusal(502, 'client_unreachable', unreachable)
    claimed = set()
    for row in candidates:
        for p in _cleanup_row_claims(row, listings.get(_reg(row)), remote, local):
            n = sources.nfc(_norm_abs(p))
            if n in wanted:
                claimed.add(n)
    return {rel for rel, a in abs_of.items() if a in claimed}


def _cleanup_busy_folders(rows, folders, remote, local):
    """The selected empty folders a live torrent saves into now (C27).

    The scan left out every folder the client saves into, but a torrent added or
    moved since can point at one, and a torrent missing its files has an empty
    folder of its own. Any live torrent whose save path, folder or content path
    is the folder or inside it keeps it out of the script. Compared in NFC
    (C25). The folders above each of those paths are gathered once, so this is
    one pass over the listing, not a product of the two.
    """
    if not folders:
        return set()
    nfc = sources.nfc
    base = nfc(_norm_abs(local))
    inside = base.rstrip('/') + '/'
    targets = set()
    for r in rows:
        sp = sources.remap_path(r.get('save_path') or '', remote, local)
        cp = r.get('content_path') or ''
        for p in (sp, sources.content_root(sp, r.get('name') or '') if sp else '',
                  sources.remap_path(cp, remote, local) if cp else ''):
            n = nfc(_norm_abs(p)) if p else ''
            while n.startswith(inside) and n not in targets:
                targets.add(n)
                n = posixpath.dirname(n)
    return {f for f in folders if nfc(_norm_abs(f'{base}/{f}')) in targets}


def _cleanup_script_response(cfg, selection):
    """`orphaned_torrents_delete` — a delete script for an explicit, re-verified selection.

    **A selection is required** (C14, decided 2026-09-13: remove `delete_selected`
    end-to-end and require a non-empty selection here). An unselected script over
    every orphan had no UI caller, and CLEANUP §6 rules out "clean everything":
    C2's failure mode is one click from catastrophic, so nothing may be pre-armed.

    A path is accepted only if the last audit listed it as a non-excluded orphan
    or a leftover link (C17) — a record's own path or one of its `other_paths`.
    A leftover record never lists its inode's claimed path, so that path can
    never be selected. Then:

    * any `unverified` path → 409 `unverified`, so the rule is not only a
      disabled checkbox;
    * the live re-verify (`_cleanup_live_claims`) — refusals as documented there;
    * claimed paths are dropped and the header says how many;
    * nothing left → 409 `nothing_left`, not a script that does nothing.

    `folders` (C27) selects empty folders the last scan listed, beside or
    instead of files. The same live listing drops any a torrent now saves into
    (`_cleanup_busy_folders`), and the script removes the rest with `rmdir`
    only, so one that gained a file since is left with it.

    The body stays plain text so copy and download are unchanged; what the page
    needs to correct its subtitle rides response headers — the verification
    time, the dropped count, the files in the script and the bytes it can free
    at most. Dedupe's script path is untouched by any of this.
    """
    raw = selection.get('paths') if isinstance(selection, dict) else None
    wanted = list(dict.fromkeys(str(p).replace('\\', '/') for p in
                                (raw if isinstance(raw, list) else []) if str(p).strip()))
    raw = selection.get('folders') if isinstance(selection, dict) else None
    wanted_folders = list(dict.fromkeys(
        f for f in (str(p).replace('\\', '/').strip('/') for p in
                    (raw if isinstance(raw, list) else [])) if f))
    if not wanted and not wanted_folders:
        return _CleanupRefusal(
            400, 'selection_required',
            "Select the files to delete first — a delete script is only built for an explicit "
            "selection.").response()
    if not cfg.get('LOCAL_PATH'):
        return _CleanupRefusal(
            400, 'local_path_unset',
            "Your torrent folder (LOCAL_PATH) is not configured, so the selection cannot be "
            "checked against your torrent client. Set it in Config first.").response()

    beside = {}
    records, excluded_count = _cleanup_records(folders_out=beside)
    by_path = {}
    for rec in records:
        for p in _cleanup_paths(rec):
            by_path[p] = rec
    known = [p for p in wanted if p in by_path]
    listed_empty = {f['path'] for f in (beside.get('empty') or {}).get('folders') or []}
    known_folders = [f for f in wanted_folders if f in listed_empty]
    not_in_report = len(wanted) - len(known) + len(wanted_folders) - len(known_folders)
    unverified = sum(1 for p in known if by_path[p].get('unverified'))
    if unverified:
        return _CleanupRefusal(
            409, 'unverified',
            f"{unverified} of the selected files could not be checked on the last scan, so no "
            f"delete script was built. They become checkable again after a scan that reads every "
            f"torrent's file list.", unverified=unverified).response()
    if not known and not known_folders:
        return _CleanupRefusal(
            409, 'nothing_left',
            "None of the selected files are orphaned in the last scan, so there is nothing to "
            "delete.", dropped=0, not_in_report=not_in_report).response()

    live = {}
    try:
        claimed = _cleanup_live_claims(cfg, known, seen=live)
    except _CleanupRefusal as refusal:
        return refusal.response()
    kept = [p for p in known if p not in claimed]
    if claimed:
        log.info("Cleanup: %d of %d selected file(s) are claimed by a torrent now — "
                 "left out of the delete script", len(claimed), len(known))
    busy = _cleanup_busy_folders(live.get('rows') or [], known_folders,
                                 cfg.get('REMOTE_PATH', ''), cfg.get('LOCAL_PATH', ''))
    kept_folders = [f for f in known_folders if f not in busy]
    if busy:
        log.info("Cleanup: %d of %d selected empty folder(s) are where a torrent saves now — "
                 "left out of the delete script", len(busy), len(known_folders))
    if not kept and not kept_folders and not known:
        return _CleanupRefusal(
            409, 'nothing_left',
            f"Every selected folder is one a torrent in your client saves into now "
            f"({len(busy)} folder{'s' if len(busy) != 1 else ''}), so there is nothing to remove.",
            dropped=0, not_in_report=not_in_report).response()
    if not kept and not kept_folders:
        return _CleanupRefusal(
            409, 'nothing_left',
            f"Every selected file is in use by a torrent in your client now "
            f"({len(claimed)} file{'s' if len(claimed) != 1 else ''}), so there is nothing to delete.",
            dropped=len(claimed), not_in_report=not_in_report).response()

    units, by_record = [], {}
    for p in kept:
        rec = by_path[p]
        unit = by_record.get(id(rec))
        if unit is None:
            unit = by_record[id(rec)] = {
                'paths': [], 'size': rec.get('size') or 0, 'state': _cleanup_state(rec),
                '_all': set(_cleanup_paths(rec)),
            }
            units.append(unit)
        unit['paths'].append(p)
    for unit in units:
        # An inode's bytes go only when every one of its paths goes, and only a
        # last copy frees anything when they do.
        unit['frees'] = unit['state'] == 'last_copy' and set(unit['paths']) == unit.pop('_all')

    verified_at = int(time.time())
    safe_folders = {str(r['excl_folder']).replace('\\', '/') for r in records if r.get('excl_folder')}
    script = build_cleanup_script(
        units, verified_at=verified_at, dropped=len(claimed), not_in_report=not_in_report,
        excluded_count=excluded_count, safe_folders=safe_folders,
        landmarks=_cleanup_landmarks(live.get('rows') or [], cfg.get('REMOTE_PATH', ''),
                                     cfg.get('LOCAL_PATH', '')),
        empty_folders=kept_folders, folders_dropped=len(busy),
        torrent_root=cfg.get('LOCAL_PATH') or None)
    resp = app.response_class(script, mimetype='text/plain; charset=utf-8')
    resp.headers['X-Auditorr-Verified-At'] = str(verified_at)
    resp.headers['X-Auditorr-Dropped'] = str(len(claimed))
    resp.headers['X-Auditorr-Files'] = str(len(kept))
    resp.headers['X-Auditorr-Folders'] = str(len(kept_folders))
    resp.headers['X-Auditorr-Folders-Dropped'] = str(len(busy))
    resp.headers['X-Auditorr-Freeable'] = str(sum(u['size'] for u in units if u['frees']))
    return resp


def _dedupe_script_response(cfg, selection):
    """The Dedupe script, for an explicit selection of groups.

    * **No selection, no script** — 400 `selection_required` for a GET, `{}`,
      `{groups: []}` or a `groups` that is not a list. `if selection.get('groups')`
      read `[]` as "no filter" and scripted every group: the 2026-09-10 review's
      note under S10, and the shape Cleanup closed as C14.
    * A group is selected by its id **or any member path**. An open tab from
      before Phase 10 posts the old canonical path, and every one of those is a
      member path — so a stale bundle still selects exactly its groups.
    * Nothing to script → 409 `nothing_selected`: no group matched, every match
      changed since the scan (`stale`), or none keeps two copies inside the
      script root.

    Built from `scripts.build_dedupe_report`, the page's own builder (F13). The
    body stays plain text; what was actually scripted rides `X-Auditorr-*`
    headers, for the dialog's subtitle.
    """
    raw = selection.get('groups') if isinstance(selection, dict) else None
    wanted = ({str(g).replace('\\', '/') for g in raw if str(g).strip()}
              if isinstance(raw, list) else set())
    if not wanted:
        return _CleanupRefusal(
            400, 'selection_required',
            "Select the duplicate groups to link first — a dedupe script is only built for an "
            "explicit selection.").response()

    # The compact row, or both lists from one generation (R6, S04).
    report = build_dedupe_report(*_dedupe_records(), cfg)
    chosen = [g for g in report['groups']
              if g['id'] in wanted
              or any(p['path'] in wanted for m in g['members'] for p in m['paths'])]
    stale = sum(1 for g in chosen if not g['selectable'])
    units, _ = dedupe_script_units([g for g in chosen if g['selectable']])
    if not units:
        if not chosen:
            message = ("None of the selected groups are among the last scan's duplicates, so there "
                       "is nothing to link.")
        elif stale == len(chosen):
            message = ("Every selected group has changed since the last scan — a copy is gone. Scan "
                       "again to refresh the page.")
        else:
            message = ("None of the selected groups keeps two copies inside the folder the script "
                       "runs from, so there is nothing to link.")
        return _CleanupRefusal(409, 'nothing_selected', message, stale=stale).response()

    log.info("Dedupe: script built for %d of %d selected group(s)", len(units), len(chosen))
    script = build_dedupe_script(
        [g for g, _ in units], script_root=report['script_root'], generated_at=int(time.time()),
        excluded_count=report['excluded_count'], stale=stale)
    resp = app.response_class(script, mimetype='text/plain; charset=utf-8')
    resp.headers['X-Auditorr-Groups'] = str(len(units))
    resp.headers['X-Auditorr-Files'] = str(sum(len(m) for _, m in units))
    resp.headers['X-Auditorr-Frees-Up-To'] = str(sum(g['size'] * (len(m) - 1) for g, m in units))
    return resp


@app.route('/api/actions/script/<script_type>', methods=['GET', 'POST'])
@require_auth
def get_action_script(script_type):
    cfg = db_load_config()
    # POST carries a selection from a workflow page: {'paths': [...]} for the
    # Cleanup delete script, {'groups': [...]} for dedupe. Neither script is ever
    # built without one.
    selection = (request.get_json(silent=True) or {}) if request.method == 'POST' else None
    if script_type == 'orphaned_torrents_delete':
        # Built from the compact `cleanup` row and a live check of the client —
        # never from the full torrent list, and never without a selection.
        return _cleanup_script_response(cfg, selection or {})
    if script_type == 'dedupe':
        return _dedupe_script_response(cfg, selection or {})
    return jsonify({"status": "error", "message": "Unknown script type"}), 400


@app.route('/api/actions/sonarr_rescan', methods=['POST'])
@require_auth
def actions_sonarr_rescan():
    return _rescan_response('sonarr')


@app.route('/api/actions/radarr_rescan', methods=['POST'])
@require_auth
def actions_radarr_rescan():
    return _rescan_response('radarr')


def _rescan_response(service):
    """Run a rescan and report what the arr actually decided, not just that we asked.

    arr_rescan probes each target through /api/v3/manualimport, so a scan the arr
    will refuse (a downgrade, or a non-repack over a repack) comes back with its
    reason attached instead of a bare success the UI would render as a green toast.
    """
    data = request.json or {}
    cfg  = db_load_config()
    try:
        outcome = arr_rescan(cfg, service, data.get('paths', []))
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        log.exception("Error in %s_rescan", service)
        return jsonify({"status": "error", "message": str(e)}), 400
    rejected = [r for r in outcome['results'] if r['rejections']]
    return jsonify({
        "status":   "success",
        "count":    outcome['count'],
        "results":  outcome['results'],
        "rejected": len(rejected),
    })


@app.route('/api/actions/sonarr_search', methods=['POST'])
@require_auth
def actions_sonarr_search():
    data      = request.json or {}
    file_path = data.get('path', '')
    cfg       = db_load_config()
    try:
        result = arr_search(cfg, 'sonarr', file_path)
        return jsonify({"status": "success", **result})
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except LookupError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except ConnectionError as e:
        log.exception("HTTP error in sonarr_search")
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        log.exception("Error in sonarr_search")
        return jsonify({"status": "error", "message": str(e)}), 400


@app.route('/api/actions/radarr_search', methods=['POST'])
@require_auth
def actions_radarr_search():
    data      = request.json or {}
    file_path = data.get('path', '')
    cfg       = db_load_config()
    try:
        result = arr_search(cfg, 'radarr', file_path)
        return jsonify({"status": "success", **result})
    except ValueError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except LookupError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    except ConnectionError as e:
        log.exception("HTTP error in radarr_search")
        return jsonify({"status": "error", "message": str(e)}), 400
    except Exception as e:
        log.exception("Error in radarr_search")
        return jsonify({"status": "error", "message": str(e)}), 400


@app.route('/api/upload_stats')
@require_auth
def get_upload_stats():
    from_date = request.args.get('from') or None
    to_date   = request.args.get('to')   or None
    days      = 30
    if from_date or to_date:
        stats = compute_upload_stats(from_date=from_date, to_date=to_date)
    else:
        days = request.args.get('days', 30, type=int)
        if days != 0:
            days = max(1, min(365, days))
        stats = compute_upload_stats(days)
    if stats is None:
        return jsonify({"status": "pending", "message": "Not enough data yet. Upload stats require at least 2 audits."})
    # The equal window before this one, for the Trackers page's comparison. A
    # To with no From is open at the start, so it has no window before it.
    try:
        stats['previous'] = (compute_previous_upload(days, from_date=from_date, to_date=to_date)
                             if from_date or not to_date else None)
    except Exception as e:
        log.warning(f"Previous upload window failed: {e}")
        stats['previous'] = None
    return jsonify(stats)


@app.route('/api/upload_snapshots')
@require_auth
def get_upload_snapshots():
    days  = request.args.get('days', 7, type=int)
    days  = max(1, min(90, days))
    snaps = db_get_upload_snapshots(since_days=days)
    return jsonify({"snapshots": snaps})


@app.route('/api/upload_snapshots/source_counts')
@require_auth
def get_upload_snapshot_source_counts():
    return jsonify(db_count_upload_snapshots_by_source())


@app.route('/api/upload_snapshots/retag', methods=['POST'])
@require_auth
def retag_upload_snapshots():
    data      = request.json or {}
    from_date = (data.get('from') or '').strip() or None
    to_date   = (data.get('to')   or '').strip() or None
    source    = (data.get('source') or '').strip()
    if not from_date and not to_date:
        return jsonify({"status": "error", "message": "At least one of 'from' or 'to' is required"}), 400
    if source not in ('qbit', 'qui'):
        return jsonify({"status": "error", "message": "source must be 'qbit' or 'qui'"}), 400
    snap_count, run_count = db_retag_upload_snapshots(from_date, source, to_date_str=to_date)
    return jsonify({"status": "success", "updated": snap_count, "audit_runs_updated": run_count})


@app.route('/api/upload_snapshots/delete', methods=['POST'])
@require_auth
def delete_upload_snapshots():
    data      = request.json or {}
    from_date = (data.get('from') or '').strip() or None
    to_date   = (data.get('to')   or '').strip() or None
    if not from_date and not to_date:
        return jsonify({"status": "error", "message": "At least one of 'from' or 'to' is required"}), 400
    snap_count, run_count = db_delete_upload_snapshots(from_date, to_date_str=to_date)
    return jsonify({"status": "success", "deleted": snap_count, "audit_runs_deleted": run_count})


@app.route('/api/workflows/acquire_prefs', methods=['POST'])
@require_auth
def workflows_acquire_prefs():
    data = request.json or {}
    cfg = db_load_config()
    if 'ACQUIRE_DOWNLOAD_FROM' in data:
        cfg['ACQUIRE_DOWNLOAD_FROM'] = [s for s in data['ACQUIRE_DOWNLOAD_FROM'] if isinstance(s, str)]
    if 'ACQUIRE_SEEDING_ON' in data:
        cfg['ACQUIRE_SEEDING_ON'] = [s for s in data['ACQUIRE_SEEDING_ON'] if isinstance(s, str)]
    db_save_config(cfg)
    return jsonify({"status": "success"})


@app.route('/api/workflows/indexers')
@require_auth
def workflows_indexers():
    cfg = db_load_config()
    try:
        indexers, usenet = fetch_arr_indexers(cfg)
    except Exception as e:
        log.exception("Error fetching Arr indexers")
        return jsonify({"status": "error", "message": str(e)}), 400
    # `usenet` is listed so the Backfill page can clear a stored choice of one (B14).
    return jsonify({"status": "success", "indexers": indexers, "usenet": usenet})


# ---------------------------------------------------------------------------
# Workflow report endpoints (Triage / Cleanup / Dedupe)
# ---------------------------------------------------------------------------

# One video extension set, shared with Backfill (`arr.VIDEO_EXTENSIONS`). This was
# a narrower local copy, and `_classify_triage_junk` calls anything outside it a
# sidecar — so a `.m4v` film was offered as "`.m4v` files", one click from hiding it.
_VIDEO_EXTS = VIDEO_EXTENSIONS
_TRIAGE_GROUP_CAP = 500
# Hard cap per /triage/verify request. The client sends smaller batches
# sequentially, so the per-torrent tracker fan-out (8-wide pools in sources/)
# never runs longer than a few seconds per HTTP request and total concurrency
# against qui/qBittorrent stays at the audit's own ceiling.
_TRIAGE_VERIFY_BATCH_MAX = 200

# Cap on one import-check request. This is one arr call per item and the client
# polls it every few seconds, so it is deliberately smaller than the tracker
# verify batch — a rescan selection is a handful of rows, not a whole library.
_IMPORT_CHECK_MAX = 60


def _literal_pattern(path, subtree=False):
    """One exclusion rule built from a real path — never a glob (C8).

    `literal:` exists because release names contain `[`, `]`, `*` and `?`, and
    every other path rule runs through fnmatch. See `exclusions._LITERAL_DOC`.
    """
    p = str(path).replace('\\', '/').strip('/')
    return f"literal:{p}/" if subtree else f"literal:{p}"


def _excl_folder(records):
    """The audit's agreed `excl_folder` for a torrent's records, or ''.

    Every record of a hash carries the same stamp, so disagreement means the
    group spans hashes or a record predates the field — either way the honest
    answer is "not established", which falls back to per-file rules.
    """
    folders = {str(f.get('excl_folder') or '') for f in records}
    return folders.pop() if len(folders) == 1 else ''


def _triage_exclusion_patterns(paths, folder):
    """Exclusion rules for one Triage row (T6).

    `folder` is the audit's `excl_folder` stamp — the directory it established is
    safe to exclude wholesale, or empty. When there is one, the row is a single
    literal subtree rule; otherwise every file gets its own exact rule.

    **The endpoint deliberately makes no judgement of its own here.** It used to
    re-derive the common folder from `paths` and accept it at two segments or
    deeper, which was a proxy for "is this a category dir" and measurably wrong:
    a torrent saved with no category directory has its release folder one
    segment down, and the rule refused it in favour of nine per-file rules long
    enough for the config cap to refuse those in turn. Only the audit can see
    the whole torrent, every other torrent's paths, and the media tree, which is
    what the real test needs — see `audit._mark_whole_torrents`.

    A single-file torrent gets an exact rule regardless: the audit will not stamp
    a folder it does not own, and a lone file's parent is usually shared.
    """
    norm = [str(p).replace('\\', '/') for p in paths if p]
    if folder and len(norm) > 1:
        return [_literal_pattern(folder, subtree=True)]
    return [_literal_pattern(p) for p in norm]


def _triage_verdict_under(alternatives, health):
    """Select a verdict from its live-health alternatives (None → drop row)."""
    if health == 'working':
        return alternatives['working']
    if health == 'unregistered':
        return alternatives['unregistered']
    return alternatives['other']


@app.route('/api/workflows/exclude', methods=['POST'])
@require_auth
def workflows_exclude():
    """Append patterns to the Excluded Files & Folders config list.

    This writes `EXCLUSION_PATTERNS` through `db_save_config`, which is a bare
    INSERT OR REPLACE and validates nothing — `validate_config` runs only on the
    config POST. So the caps it enforces on this exact key have to be enforced
    *here* too, or a click-through session writes a list the Config page then
    refuses to save, and the error ("EXCLUSION_PATTERNS[47] must not exceed 200
    characters") blocks every unrelated setting on that page until the user
    finds and hand-trims the list. Both limits are reachable in one sitting: a
    200-character relative path on a nested season pack with a long scene name,
    and 100 patterns in an afternoon of clicking Exclude on a messy library.

    Refusal is reported rather than swallowed — "3 of 5 added; 2 were too long"
    beats a green toast over a list that is now unsaveable.
    """
    data = request.json or {}
    patterns = [str(p).strip() for p in (data.get('patterns') or []) if str(p).strip()]
    if not patterns:
        return jsonify({"status": "error", "message": "No patterns provided"}), 400
    cfg = db_load_config()
    existing = [p for p in cfg.get('EXCLUSION_PATTERNS', []) if isinstance(p, str)]
    seen = {p.strip().lower() for p in existing}
    added = duplicates = too_long = no_room = 0
    for p in patterns:
        if p.lower() in seen:
            duplicates += 1
            continue
        if len(p) > EXCLUSION_PATTERN_MAX_CHARS:
            too_long += 1
            continue
        if len(existing) >= EXCLUSION_PATTERNS_MAX:
            no_room += 1
            continue
        existing.append(p)
        seen.add(p.lower())
        added += 1
    cfg['EXCLUSION_PATTERNS'] = existing
    if added:
        db_save_config(cfg)
        # No file changed, so the watcher will never notice this on its own — but
        # every count auditorr reports just moved. Debounced, so clicking through a
        # page of suggestion chips still costs one scan.
        nudge_watchdog('exclusion patterns added')

    # Each refusal names its own remedy: trimming the list fixes the count cap
    # and does nothing for an over-long path, so one shared "trim the list"
    # sent half of these users somewhere useless.
    refusals, remedies = [], []
    if too_long:
        refusals.append(f"{too_long} too long (over {EXCLUSION_PATTERN_MAX_CHARS} characters)")
        remedies.append("write a shorter rule for those by hand")
    if no_room:
        refusals.append(f"{no_room} would pass the {EXCLUSION_PATTERNS_MAX}-pattern limit")
        remedies.append("remove rules you no longer need")
    if refusals:
        message = (f"Added {added} of {len(patterns)} — "
                   + ", ".join(refusals)
                   + f". In Config → Excluded Files & Folders, {' and '.join(remedies)}.")
        log.warning("Exclude refused %d pattern(s): %s", too_long + no_room, "; ".join(refusals))
    else:
        message = f"Added {added} exclusion rule{'' if added == 1 else 's'}"
    return jsonify({
        "status":     "success",
        "added":      added,
        "duplicates": duplicates,
        "refused":    too_long + no_room,
        "too_long":   too_long,
        "no_room":    no_room,
        "total":      len(existing),
        "message":    message,
    })


# Candidate searches a removal resolution runs before it stops and calls itself
# bounded. Each round searches near every member found so far; the second round
# almost always finds nothing new, so this only guards a pathological chain.
_REMOVAL_ROUNDS = 5
# A client can drop a torrent a moment after its API returns, so a removal still
# listed on the first look is looked at once more before it is reported as such.
_REMOVAL_RECHECK_SECS = 2


def _reg(row):
    """This live row's registration key (S05) — `(instance_id, hash)`, spelled.

    Every live listing carries `reg`; the fallback derives it for a row built by
    hand or by a stale caller. With qbit, or any qui row whose instance is
    unknown, this is the bare hash — so a one-client install's keys are exactly
    what they were before Phase 13.
    """
    return row.get('reg') or sources.registration_key(row.get('instance_id'), row.get('hash'))


def _resolve_registrations(rows, keys):
    """`(regs, ambiguous, missing)` — keys posted by a page, against the live listing.

    A key is a registration key or a bare infohash: every existing page posts
    hashes, and a hash is still the whole answer wherever a torrent is
    registered once. Where it is registered on **more than one instance** there
    is no honest way to pick, so the key is returned as `ambiguous` (naming the
    instances, by name, because that is what the user has to act on) and nothing
    acts on it — S05's rule, and R1's one layer up: "could not tell which" is
    not "the first one".
    """
    by_reg, by_hash = {}, {}
    for r in rows:
        reg = _reg(r)
        by_reg[reg] = r
        by_hash.setdefault(r.get('hash'), []).append(reg)
    regs, ambiguous, missing = [], [], []
    for key in dict.fromkeys(str(k) for k in keys if k):
        if key in by_reg:
            regs.append(key)
            continue
        found = by_hash.get(key) or []
        if len(found) == 1:
            regs.append(found[0])
        elif found:
            ambiguous.append({
                'hash': key,
                'instances': [str(by_reg[f].get('instance_name')
                                  or by_reg[f].get('instance_id') or '?') for f in found],
            })
        else:
            missing.append(key)
    return regs, ambiguous, missing


def _ambiguous_registration_refusal(ambiguous):
    """409 `registration_ambiguous`, in `ArrErrorsWarning`'s plain-sentence idiom."""
    names = ', '.join(sorted({n for a in ambiguous for n in a['instances']})[:4])
    log.warning("Refusing: %d selected torrent(s) are registered on more than one instance "
                "and the request did not say which", len(ambiguous))
    return jsonify({
        "status": "error", "code": "registration_ambiguous",
        "ambiguous": ambiguous,
        "message": (f"{len(ambiguous)} of the selected torrent"
                    f"{'s are' if len(ambiguous) != 1 else ' is'} registered on more than one "
                    f"instance ({names}), and this request does not say which one to act on. "
                    "Nothing was done. Open the row from the instance you mean, or remove the "
                    "extra registration in your client first."),
    }), 409


def _removal_ownership(cfg, rows, seed_regs, near=None, bound=None):
    """Everything removing these torrents could touch, and who else holds each file (S01).

    The question Trumped answers before a trump, asked with Trumped's primitives
    rather than a third copy of them: `_trump_candidates` for the pre-filter
    (overlapping content roots, or size within 1% — **never exact size**, TR2)
    and `_cross_seed_group` for membership, the closure over shared file paths.

    One thing is added. Candidates are searched near **every member found so
    far**, round after round, not only near the seeds. A sidecar-only torrent
    sharing a file with a seed's cross-seed need share nothing with the seed —
    its root sits inside the cross-seed's, not the seed's, and its size is
    nowhere near — so a single search from the seeds never meets it, and
    removing that cross-seed with its files breaks it (the outside review's
    design amendment 2). The rounds stop when a search finds nobody new, which
    is the second round on any ordinary library.

    Returns `{by_reg, paths, holders, groups, unknown, bounded}`: `paths` is
    `{registration key: [paths] | None}` for every torrent asked, `holders` is
    `{path: {registration keys}}`, `groups` is `{seed reg: [member rows]}`,
    `unknown` counts asked torrents outside every group whose listing is `None`
    (a torrent that may share a file and could not say), and `bounded` is true
    when the search was cut short. `_removal_file_decision` reads all of it.

    **Keyed by registration, not by hash** (S05): the same torrent on two qui
    instances is two registrations that can hold two different sets of bytes,
    and a hash-keyed map kept whichever came first. `_reg` gives the bare hash
    back where there are no instances, so a one-client answer is unchanged.

    `near(rows, members)` and `bound` replace the pre-filter and how many file
    lists it may ask for. Prune passes its own (`prune.near_torrents`): a season
    of singles is sixty members of one size, which Trumped's 1% rule would fill
    with other shows' episodes.
    """
    near = near or _trump_candidates
    bound = bound or _TRUMP_CANDIDATE_BOUND
    by_reg = {_reg(r): r for r in rows}
    seeds = [by_reg[k] for k in dict.fromkeys(seed_regs) if k in by_reg]
    paths, bounded, members = {}, False, list(seeds)
    for _ in range(_REMOVAL_ROUNDS):
        candidates, prefilter = near(rows, members)
        bounded = bounded or prefilter['bounded']
        fresh = [c for c in candidates if _reg(c) not in paths]
        room = bound - len(paths)
        if len(fresh) > room:
            bounded, fresh = True, fresh[:max(room, 0)]
        if not fresh:
            break
        got = sources.fetch_torrent_file_paths(cfg, fresh)
        for c in fresh:
            paths[_reg(c)] = got.get(_reg(c))
        members, _, _ = _cross_seed_group([by_reg[k] for k in paths], paths, seeds)
    else:
        bounded = True

    holders = {}
    for key, listing in paths.items():
        for p in listing or ():
            holders.setdefault(p, set()).add(key)
    asked = [by_reg[k] for k in paths]
    groups = {}
    for s in seeds:
        group, _, _ = _cross_seed_group(asked, paths, s)
        groups[_reg(s)] = group or [{**s, 'paths': []}]
    in_groups = {_reg(g) for group in groups.values() for g in group}
    unknown = sum(1 for key, listing in paths.items()
                  if listing is None and key not in in_groups)
    return {'by_reg': by_reg, 'paths': paths, 'holders': holders, 'groups': groups,
            'unknown': unknown, 'bounded': bounded}


def _removal_file_decision(own, key, removal):
    """`('delete' | 'keep', reason)` for one **registration** of a removal set (S01).

    Files are deleted only when ownership is **established**: the torrent's own
    listing is usable, no torrent that survives the removal holds any of its
    paths, and nothing about the answer is unknown. Anything else keeps them —
    the user's decision (a), 2026-09-15: a registration-only removal harms
    nothing, and its worst case is an orphan, which Cleanup re-verifies against
    the client before it will delete anything.

    The reasons, in the order they are checked:

    * `not_in_client` — the torrent is not in the listing at all.
    * `unusable_listing` — its own listing is `None` *or* `[]`. `[]` is an
      honest answer for a candidate (it holds nothing to share) but not for the
      torrent being removed: its files are exactly what the listing failed to
      name. Trumped's seed rule.
    * `shared` — a survivor holds one of its paths. A survivor holding a
      *different path to the same inode* (a distinct hardlink) does not count:
      deleting this torrent drops only its own link.
    * `unknown` — a candidate's listing could not be read, or the search was
      bounded. Either could be a survivor this answer cannot see.
    * `requested` — none of the above; the files go, as asked.
    """
    if key not in own['by_reg']:
        return 'keep', 'not_in_client'
    listing = own['paths'].get(key)
    if not listing:
        return 'keep', 'unusable_listing'
    if any(o not in removal for p in listing for o in own['holders'].get(p, ())):
        return 'keep', 'shared'
    if own['unknown'] or own['bounded']:
        return 'keep', 'unknown'
    return 'delete', 'requested'


def _keeps_files(mode):
    """True when a removal request asked to keep every file.

    Only an explicit no keeps them. `auto`, `true` and an **omitted** value all
    take the ownership-checked path. An omitted value used to default to `True`
    and delete with no check at all, and the only caller in auditorr sends
    `auto` — decided by the user, 2026-09-15, so no unchecked delete mode
    survives as an API affordance.
    """
    if mode is None or mode is False:
        return True
    if isinstance(mode, str):
        return mode.strip().lower() in ('false', 'keep', 'no', '0')
    return mode == 0


def _removal_plan_refusal(own, plan, decisions):
    """None when the confirmed plan still holds, else a 409 `plan_changed`.

    **The confirmed plan binds** — the user's TR5 decision for Trumped
    ("grown ⇒ refuse", 2026-09-13), and the outside review's design amendment 2
    for any destructive group. The modal posts what it showed: each group's
    members and each removed torrent's file decision. The server has just
    re-resolved, and refuses when:

    * a group gained or lost a member — new information about what is touched;
    * a torrent shown **keeping** its files would now have them deleted. A
      decision the plan does not name was never shown going, so it counts as
      shown kept.

    A flip the other way — shown deleted, now kept — is the safe direction and
    goes ahead; the route reports it.

    Every key here is a **registration** key; the route normalises the posted
    plan with `_plan_in_registrations` first, so a page that posts bare hashes
    (every page before S05, and every page on a one-client install, where the
    two spellings are the same string) is compared like for like.
    """
    posted_groups = plan.get('groups') if isinstance(plan.get('groups'), dict) else {}
    posted_files = plan.get('files') if isinstance(plan.get('files'), dict) else {}
    added = lost = 0
    for seed, shown in posted_groups.items():
        shown = {str(h) for h in (shown if isinstance(shown, list) else [])}
        now = {_reg(g) for g in own['groups'].get(str(seed), [])}
        added += len(now - shown)
        lost += len(shown - now)
    now_deleting = sum(1 for key, (files, _) in decisions.items()
                       if files == 'delete' and posted_files.get(key) != 'delete')
    if not (added or lost or now_deleting):
        return None
    log.warning("Client delete: refusing — the plan changed since it was shown "
                "(%d added, %d gone, %d would now delete files)", added, lost, now_deleting)
    parts = ([f"{added} more torrent{'s' if added != 1 else ''} share these files"] if added else []) + \
            ([f"{lost} no longer {'do' if lost != 1 else 'does'}"] if lost else []) + \
            ([f"{now_deleting} would now have files deleted that were shown as kept"] if now_deleting else [])
    return jsonify({
        "status": "error", "code": "plan_changed",
        "added": added, "lost": lost, "now_deleting": now_deleting,
        "message": f"What this removal would do has changed since the dialog opened — {'; '.join(parts)}. "
                   "Nothing was removed. Review it and confirm again.",
    }), 409


def _plan_in_registrations(rows, plan):
    """The confirmed plan with every posted key resolved to a registration key.

    A bare hash resolves only when exactly one registration carries it; where
    several do it is left alone, which reads as a membership change and refuses
    — the fail-safe direction, and the same rule `_resolve_registrations` takes.
    """
    if not isinstance(plan, dict):
        return None
    single = {}
    for r in rows:
        h = r.get('hash')
        single[h] = None if h in single else _reg(r)
    resolve = lambda k: single.get(str(k)) or str(k)          # noqa: E731
    groups = plan.get('groups') if isinstance(plan.get('groups'), dict) else {}
    files  = plan.get('files') if isinstance(plan.get('files'), dict) else {}
    return {
        'seeds':  [resolve(s) for s in (plan.get('seeds') or [])],
        'groups': {resolve(seed): [resolve(m) for m in (members if isinstance(members, list) else [])]
                   for seed, members in groups.items()},
        'files':  {resolve(k): v for k, v in files.items()},
    }


def _removal_outcomes(cfg, regs, before):
    """`{registration key: outcome}` — what the client lists after a removal (S09).

    `sources.remove_torrents` reports what it *submitted*: qui counts what it
    posted (and a later instance's `raise_for_status` loses the earlier
    instances' outcomes with the request), qbit counts hashes that existed.
    Neither says what left. Rather than rewrite both backends' return contract,
    this looks — one `list_torrents_detailed` — and answers per hash:

    * `removed` — listed before, absent now, from an instance that answered;
    * `already_gone` — not listed before either;
    * `still_listed` — still there. Looked at once more after
      `_REMOVAL_RECHECK_SECS`, since a client can drop a torrent a moment
      after its API returns; **not verified against a live qui bulk action**,
      which may apply asynchronously — the re-check is the allowance for it;
    * `unknown` — its instance did not answer, so absence means nothing.

    **Per registration, not per hash** (S05). Asking whether the *hash* is still
    listed reads a correct removal as `still_listed` the moment the same torrent
    is registered on a second instance — the page then marks it "removal
    unconfirmed" for something that worked. The question is whether *this*
    registration is still there.

    The page dismisses only `removed` and `already_gone` rows and names the rest.
    """
    instance_of = {_reg(r): r.get('instance_name') for r in before}

    def _look():
        try:
            rows, report = sources.list_torrents_detailed(cfg)
        except Exception as e:
            log.warning("Client delete: could not list the client afterwards (%s)", type(e).__name__)
            return None
        failed = {str(f.get('name')) for f in report.get('instances_failed') or []}
        listed = {_reg(r) for r in rows}
        out = {}
        for key in regs:
            inst = instance_of.get(key)
            if failed and (inst is None or str(inst) in failed):
                out[key] = 'unknown'
            elif key in listed:
                out[key] = 'still_listed'
            else:
                out[key] = 'removed' if key in instance_of else 'already_gone'
        return out

    out = _look() or {key: 'unknown' for key in regs}
    lingering = [key for key in regs if out[key] == 'still_listed']
    if lingering:
        time.sleep(_REMOVAL_RECHECK_SECS)
        again = _look()
        if again:
            for key in lingering:
                out[key] = again[key]
    return out


@app.route('/api/workflows/remove_torrents', methods=['POST'])
@require_auth
def workflows_remove_torrents():
    """Remove selected torrents from the client, deleting files only where it is established safe.

    `delete_files` is `false` (keep every file) or anything else — `auto`,
    `true`, or omitted — which takes the ownership-checked path: per torrent,
    files go only when no surviving torrent holds them and nothing about that
    answer is unknown (`_removal_file_decision`). `auto` used to delete whenever
    it *found* no survivor, and a listing it could not read, a survivor it could
    not list and a survivor one `.nfo` larger all found none (S01).

    `plan` — `{seeds, groups: {seed: [keys]}, files: {key: keep|delete}}`,
    what the confirm modal showed — binds: the group is re-resolved here, once,
    and a change refuses with 409 `plan_changed` (`_removal_plan_refusal`).
    Without a plan the checks still run; there is just nothing to hold them to.

    **Every item is a registration** (S05) — `{hash, instance_id}`, which is
    what the page has always sent. A posted hash that names more than one
    registration and no instance refuses with 409 `registration_ambiguous`
    rather than acting on whichever the client listed first, and `outcomes` is
    keyed by registration so a correct removal is not reported as unconfirmed
    because the same hash is still registered elsewhere.

    The response says, per torrent, what happened to its files and why, and
    whether it actually left the client (`_removal_outcomes`) — including on a
    502, where a removal that failed part-way still reports what it removed.

    Destructive — gated behind the ALLOW_CLIENT_DELETE config flag (off by
    default) so conservative users can keep auditorr strictly read-only
    against their client. A failed instance refuses a checked removal: its
    torrents are invisible to the ownership check, not merely uncounted.
    """
    cfg = db_load_config()
    if not cfg.get('ALLOW_CLIENT_DELETE'):
        return jsonify({
            "status": "error",
            "message": "Client deletion is disabled — enable it in Config → Torrent Source first.",
        }), 403
    data  = request.json or {}
    items = list({sources.registration_key(i.get('instance_id'), str(i.get('hash'))):
                  {'hash': str(i.get('hash')), 'instance_id': i.get('instance_id')}
                  for i in (data.get('items') or []) if isinstance(i, dict) and i.get('hash')}.values())
    if not items:
        return jsonify({"status": "error", "message": "No torrent hashes provided"}), 400

    keep_files = _keeps_files(data.get('delete_files', True))
    plan = data.get('plan') if isinstance(data.get('plan'), dict) else None
    try:
        # Keeping files needs no ownership answer, so a listing short of an
        # instance is still good enough to report outcomes against.
        before = sources.list_torrents_detailed(cfg)[0] if keep_files else sources.list_torrents(cfg)
    except sources.SourceConnectionError as e:
        return jsonify({"status": "error", "message": str(e)}), 502

    # An item that names its instance is already a registration; one that does
    # not is resolved against the live listing, and refuses where several
    # registrations answer to the same hash.
    posted = [(_reg(i), i) for i in items]
    resolved, ambiguous, absent = _resolve_registrations(before, [k for k, _ in posted])
    if ambiguous:
        return _ambiguous_registration_refusal(ambiguous)
    live = {_reg(r): r for r in before}
    # A key the client does not list is still answered for — `not_in_client` /
    # `already_gone` — rather than dropped from the response.
    regs = resolved + absent
    by_key = {}
    for key in regs:
        row = live.get(key)
        fallback = next((i for k, i in posted if k == key), {'hash': key, 'instance_id': None})
        by_key[key] = ({'hash': row['hash'], 'instance_id': row.get('instance_id')}
                       if row else fallback)
    plan = _plan_in_registrations(before, plan)

    flipped = 0
    if keep_files:
        decisions = {key: ('keep', 'requested') for key in regs}
    else:
        seeds = [*(str(s) for s in ((plan or {}).get('seeds') or [])),
                 *(str(s) for s in ((plan or {}).get('groups') or {})),
                 *regs]
        own = _removal_ownership(cfg, before, seeds)
        removal = set(regs)
        decisions = {key: _removal_file_decision(own, key, removal) for key in regs}
        if plan is not None:
            refusal = _removal_plan_refusal(own, plan, decisions)
            if refusal is not None:
                return refusal
            posted = plan.get('files') or {}
            flipped = sum(1 for key, (files, _) in decisions.items()
                          if files == 'keep' and posted.get(key) == 'delete')
        kept = [r for f, r in decisions.values() if f == 'keep']
        if kept:
            log.info("Client delete: keeping files for %d of %d torrent(s) — %d shared, %d unknown, "
                     "%d unusable listing, %d not in client",
                     len(kept), len(regs), kept.count('shared'), kept.count('unknown'),
                     kept.count('unusable_listing'), kept.count('not_in_client'))

    delete_items = [by_key[k] for k in regs if k in by_key and decisions[k][0] == 'delete']
    keep_items   = [by_key[k] for k in regs if k in by_key and decisions[k][0] != 'delete']
    submitted, error = 0, None
    try:
        if delete_items:
            submitted += sources.remove_torrents(cfg, delete_items, delete_files=True)
        if keep_items:
            submitted += sources.remove_torrents(cfg, keep_items, delete_files=False)
    except sources.SourceConnectionError as e:
        error = str(e)

    outcomes = _removal_outcomes(cfg, regs, before)
    torrents = [{'reg': key, 'hash': by_key.get(key, {}).get('hash', key),
                 'instance_id': by_key.get(key, {}).get('instance_id'),
                 'files': decisions[key][0], 'reason': decisions[key][1],
                 'outcome': outcomes[key]}
                for key in regs]
    removed = sum(1 for t in torrents if t['outcome'] == 'removed')
    files_deleted = sum(1 for t in torrents if t['outcome'] == 'removed' and t['files'] == 'delete')
    log.info("Client delete: %d/%d torrent(s) left the client (%d with files deleted, %d submitted, "
             "%d still listed, %d unknown, %d kept files where deletion was shown)",
             removed, len(items), files_deleted, submitted,
             sum(1 for t in torrents if t['outcome'] == 'still_listed'),
             sum(1 for t in torrents if t['outcome'] == 'unknown'), flipped)
    # A keep-files removal touches the client and nothing else, so there is no
    # filesystem event for the watcher to see — yet the torrent is gone and
    # every count that mentions it is now wrong. Even a delete-files removal is
    # worth nudging: it makes the audit start from the last *action* rather than
    # from whichever inotify event happened to arrive last.
    if removed or submitted:
        nudge_watchdog('torrents removed via the client')
    body = {"removed": removed, "requested": len(items), "submitted": submitted,
            "files_deleted": files_deleted, "files_kept": removed - files_deleted,
            "flipped_to_keep": flipped, "torrents": torrents, "outcomes": outcomes}
    if error is not None:
        return jsonify({"status": "error", "message": error, **body}), 502
    return jsonify({"status": "success", **body})


@app.route('/api/workflows/force_import', methods=['POST'])
@require_auth
def workflows_force_import():
    """Import a torrent's files over the file Sonarr/Radarr already holds.

    The rescan action cannot reach these: the arr evaluates its upgrade and
    revision specs against the existing file and refuses anything that is not
    strictly better, which a same-quality trump replacement never is. This is
    the API form of the arr's own "Import Anyway".

    Each item is {service, connection_id, arr_id, paths}. Items are independent —
    one failure is reported against that item, not the request.
    """
    cfg   = db_load_config()
    data  = request.json or {}
    items = data.get('items') or []
    if not items:
        return jsonify({"status": "error", "message": "No items provided"}), 400

    results = []
    for item in items:
        service = str(item.get('service') or '')
        key     = str(item.get('key') or '')
        if service not in ('sonarr', 'radarr'):
            results.append({"key": key, "imported": False, "message": "Unknown service"})
            continue
        if not item.get('arr_id') or not item.get('connection_id'):
            results.append({"key": key, "imported": False,
                            "message": "No library item to replace — nothing to import over"})
            continue
        try:
            outcome = force_import_files(cfg, service, item['connection_id'], item['arr_id'],
                                         [str(p) for p in (item.get('paths') or [])])
            results.append({"key": key, **outcome})
        except ValueError as e:
            results.append({"key": key, "imported": False, "message": str(e)})
        except Exception as e:
            log.exception("Error force-importing %s %s", service, item.get('arr_id'))
            results.append({"key": key, "imported": False, "message": str(e)})

    imported = sum(1 for r in results if r.get('imported'))
    log.info("Force import: %d/%d item(s) imported", imported, len(results))
    if imported:
        nudge_watchdog('files force-imported')
    return jsonify({"status": "success", "imported": imported,
                    "requested": len(results), "results": results})


@app.route('/api/workflows/triage/replace_plan', methods=['POST'])
@require_auth
def workflows_triage_replace_plan():
    """T22 — what the replace dialog shows, read live (`_triage_replace_plan`)."""
    plan, refusal = _triage_replace_plan(db_load_config(), request.json or {})
    if refusal:
        return refusal
    return jsonify({'status': 'success', **plan})


# How long the replace watches Sonarr's file ids after sending the import. The
# command is queued, so it's a poll, as `force_import_files`' 20 s is.
_REPLACE_WAIT = 30


def _tracked_download_id(cfg, service, connection_id, arr_id, torrent_hash):
    """The arr's own download id for this torrent when its queue holds it, else None (T25).

    A pack grabbed through Sonarr (or a movie through Radarr) and not imported
    sits in its queue as `importBlocked`, and an import that doesn't name the
    download leaves it there for good. Named, the arr closes the tracked
    download once the files land. Only a download the queue actually lists is
    named, because ManualImport looks a named download up and expects to find
    it. A queue that can't be read names nothing: the import works either way,
    and only the leftover queue entry is at stake.
    """
    if not torrent_hash:
        return None
    records = queue_records_for_item(cfg, service, connection_id, arr_id) or []
    want = str(torrent_hash).upper()
    return next((r['downloadId'] for r in records
                 if str(r.get('downloadId') or '').upper() == want), None)


@app.route('/api/workflows/triage/replace', methods=['POST'])
@require_auth
def workflows_triage_replace():
    """T22 — swap a season's library files for one pack's, as hardlinks.

    The plan is read again, live, and **binds in the cautious direction**: only
    a path the dialog posted *and* the fresh plan still replaces or adds is
    imported. One the fresh plan would now skip (its library file lost its other
    link since the dialog opened, say) is dropped and named in `dropped`; one it
    would now add that the user never saw is left alone. An `unseeded` entry
    (T24) is importable only when the confirm also says `include_unseeded`, the
    dialog's switch: posting its path alone is not consent to delete the file.

    The import is ManualImport with `replaceExistingFiles`, in Copy mode
    (HardLinkOrCopy: Move would pull the file out from under the seed), scoped by
    path and, on Sonarr, by episode id and by each replaced file's whole episode
    set (amendment 1). It's confirmed by the arr's own file ids (the episodes',
    or the movie's), read with the raising reader, so a baseline that can't be
    read refuses before anything is sent (S07). No client call changes anything:
    the torrents stay as they are, and the next scan lists whatever no longer
    supplies the library.

    A Radarr plan (T26, `service: 'radarr'`) takes the same route: one release
    forced over the movie's one file, under the same rules.
    """
    cfg = db_load_config()
    data = request.json or {}
    plan, refusal = _triage_replace_plan(cfg, data)
    if refusal:
        return refusal
    posted = {str(p) for p in (data.get('paths') or [])}
    if not posted:
        return _triage_refusal('selection_required', 'Nothing was confirmed.', 400)
    importable = ('replace', 'add', 'unseeded') if data.get('include_unseeded') is True else ('replace', 'add')
    doable = [e for e in plan['entries'] if e['action'] in importable and e['path'] in posted]
    dropped = [e['label'] for e in plan['entries']
               if e['path'] in posted and e['action'] not in importable]
    if not doable:
        return _triage_refusal('nothing_to_replace',
                               f"Nothing you confirmed can still be replaced. Nothing was sent to {plan['connection_name']}.",
                               409, dropped=dropped)

    service, conn_id, arr_id = plan['service'], plan['connection_id'], plan['arr_id']
    # Sonarr's file ids are read per episode; a movie has one, Radarr's movieFileId.
    episode_ids = sorted({i for e in doable for i in e['episode_ids']}) if service == 'sonarr' else None
    try:
        before = read_arr_file_id(cfg, service, conn_id, arr_id, episode_ids=episode_ids)
    except Exception as e:
        log.warning("Triage replace: could not read the current files on %s: %s", conn_id, e)
        return _triage_refusal(f'{service}_unavailable',
                               f"{plan['connection_name']} did not report its current files, so the replace "
                               "could not be confirmed. Nothing was sent.", 502)

    conn = next(c for c in normalize_arr_connections(cfg, service=service) if c['id'] == conn_id)
    remote, local = cfg.get('REMOTE_PATH', ''), cfg.get('LOCAL_PATH', '')
    arr_remote = (conn.get('remote_path') or '').strip()
    targets = [arr_import_target(sources.remap_path(e['path'], remote, local), local, arr_remote)
               for e in doable]
    lookup = (arr_import_target(sources.remap_path(plan['folder'], remote, local), local, arr_remote)[1]
              if plan['folder'] else targets[0][0])
    try:
        force_manual_import_by_id(cfg, service, conn_id, arr_id,
                                  download_id=_tracked_download_id(cfg, service, conn_id, arr_id, plan['hash']),
                                  download_folder=lookup, only_paths=[t[1] for t in targets],
                                  import_mode='Copy', only_episode_ids=episode_ids,
                                  whole_episode_sets=([e['replaces']['episode_ids'] for e in doable if e['replaces']]
                                                      if service == 'sonarr' else None),
                                  media_folder_fallback=False)
    except ValueError as e:
        return _triage_refusal('not_importable', str(e), 409, dropped=dropped)
    except Exception as e:
        log.exception("Triage replace: the import failed on %s", conn_id)
        return _triage_refusal('import_failed', str(e), 502, dropped=dropped)

    def _landed(reading):
        """The paths of `doable` whose library file is a new one in this reading."""
        if service == 'radarr':
            return {e['path'] for e in doable} if reading and reading != before else set()
        old, new = dict(before), dict(reading)
        changed = {ep for ep in episode_ids if new.get(ep) and new.get(ep) != old.get(ep)}
        return {e['path'] for e in doable if set(e['episode_ids']) <= changed}

    done = set()
    deadline = time.monotonic() + _REPLACE_WAIT
    while True:
        try:
            done = _landed(read_arr_file_id(cfg, service, conn_id, arr_id, episode_ids=episode_ids))
        except Exception:
            pass
        if len(done) == len(doable) or time.monotonic() >= deadline:
            break
        time.sleep(2)
    replaced = [e['label'] for e in doable if e['path'] in done]
    pending = [e['label'] for e in doable if e['path'] not in done]
    log.info("Triage replace: %d of %d file(s) replaced on %s", len(replaced), len(doable), conn_id)
    if replaced:
        nudge_watchdog('library files replaced')
        # Opened from a season-pack watch's Replace (T25): that watch is now
        # done, observed the way every watch's `done` is, by the file ids.
        watch = _import_watches.get(str(data.get('watch_id') or ''))
        if watch is not None and watch.get('source') == 'season_pack' and watch.get('status') == 'ready':
            watch['message'] = f"Replaced {len(replaced)} library file{'s' if len(replaced) != 1 else ''}"
            watch['status'] = 'done'
            watch['completed_at'] = time.time()
    return jsonify({'status': 'success', 'replaced': replaced, 'pending': pending,
                    'dropped': dropped, 'requested': len(doable)})


# ── T25: Find the season pack ────────────────────────────────────────────────
# At the end of a season a good tracker kills its single episodes and posts a
# pack. Triage lists the singles as dead seeds, and Backfill lists the episodes
# nothing seeds any more. This is the path from either page to the pack in the
# library: look for the pack in the client, else search Sonarr for one, grab
# it, follow the download, then open T22's replace once it's in the client. The
# replace is the only step that touches the library, so T22's rules hold over
# all of it: a live plan, the confirmed plan binds, an unseeded episode only
# behind the dialog's switch.

def _season_pack_target(cfg, data):
    """`((conn, arr_id, season), None)` from a request body, or `(None, refusal)`."""
    conn_id = str(data.get('connection_id') or '')
    try:
        arr_id, season = int(data.get('arr_id')), int(data.get('season'))
    except (TypeError, ValueError):
        return None, _triage_refusal('bad_request', 'A season pack needs the Sonarr series and season.', 400)
    conn = next((c for c in normalize_arr_connections(cfg, service='sonarr') if c['id'] == conn_id), None)
    if conn is None:
        return None, _triage_refusal('unknown_connection', 'That Sonarr connection is no longer configured.', 404)
    return (conn, arr_id, season), None


def _season_library(cfg, conn_id, arr_id, season):
    """The season as Sonarr holds it now, one entry per episode, or None if Sonarr didn't answer.

    Each entry: Sonarr's episode id and number, whether it holds a file, that
    file's quality, and `linked`: whether the library file has another
    hardlink (True), has none and so is unseeded (False), or couldn't be stat'ed
    (None). The dialog reads it as which episodes a pack would move off their
    own torrent and which it would give a seed.
    """
    episodes = sonarr_series_episodes(cfg, conn_id, arr_id)
    try:
        index, errors = fetch_arr_media_index_result(cfg)
    except Exception as e:
        log.warning("Season pack: media index unavailable: %s", e)
        return None
    if episodes is None or any(e.get('connection_id') == conn_id for e in errors):
        return None
    files = {r['file_id']: r for r in index
             if r.get('connection_id') == conn_id and r.get('service') == 'sonarr'
             and r.get('arr_id') == arr_id and r.get('file_id')}
    out = []
    for e in sorted((e for e in episodes if e['season'] == season and e['episode'] is not None),
                    key=lambda e: e['episode']):
        lib = files.get(e['file_id']) if e['file_id'] else None
        linked = None
        if lib:
            try:
                linked = os.stat(lib['path']).st_nlink > 1
            except (OSError, ValueError):
                linked = None
        out.append({'id': e['id'], 'episode': e['episode'], 'has_file': bool(e['file_id']),
                    'quality': (lib or {}).get('file_quality_name') or '', 'linked': linked})
    return out


_SEASON_TOKEN_RE = re.compile(r'\b[Ss]\d{1,2}\b')


def _client_season_packs(rows, series, season):
    """The client's torrents named as a pack of this series' season, best first.

    By name, as Triage matches a release to the library: the parsed title
    against the series' title and its alternate titles (T15), Sonarr's
    one-sided year gate, the season, and no episode number (a single is not a
    pack). Complete packs come first, then the better release.

    A pack's name has no `SxxEyy` for the title parse to stop at, so its parsed
    title runs on through the season (`Quiet Harbour S01`, and a language tag
    after it). The title is the part before the season token.
    """
    keys = set()
    for t in [series.get('title') or '', *(series.get('alt_titles') or ())]:
        # Sonarr disambiguates with a year (`Doctor Who (2005)`), which the
        # release spells as its year token, and the title parse takes as one.
        keys |= title_match_keys(t) | title_match_keys(re.sub(r'\s*\(\d{4}\)\s*$', '', t))
    packs = []
    for r in rows:
        name = r.get('name') or ''
        parsed = parse_release_info(name)
        if parsed['season'] != season or parsed['episode'] is not None:
            continue
        title = _SEASON_TOKEN_RE.split(parsed['title'] or '', maxsplit=1)[0].strip()
        if not (title_match_keys(title) & keys) or not arr_year_ok({**parsed, 'title': title}, series):
            continue
        packs.append({
            'reg': _reg(r), 'hash': r.get('hash') or '', 'instance_id': r.get('instance_id'),
            'name': name, 'group': _display_group(name), 'quality': parsed['quality_label'],
            'size': r.get('size') or 0, 'tracker': r.get('tracker') or '',
            'complete': sources.torrent_complete(r.get('progress'), r.get('completion_on')),
            '_rank': release_quality_rank(parsed),
        })
    packs.sort(key=lambda p: (p['complete'] is True, p['_rank']), reverse=True)
    for p in packs:
        del p['_rank']
    return packs


@app.route('/api/workflows/season_pack/lookup', methods=['POST'])
@require_auth
def workflows_season_pack_lookup():
    """T25, step one — the season in the library, and any pack of it already in the client.

    Live and cheap: one Sonarr episode list, the cached media index, a stat per
    library file and one client listing. Nothing here searches an indexer,
    because a pack the client already holds needs no download.
    """
    cfg = db_load_config()
    target, refusal = _season_pack_target(cfg, request.json or {})
    if refusal:
        return refusal
    conn, arr_id, season = target
    library = _season_library(cfg, conn['id'], arr_id, season)
    titles, title_errors = fetch_arr_all_titles_result(cfg)
    series = next((t for t in titles if t.get('service') == 'sonarr'
                   and t.get('connection_id') == conn['id'] and t.get('arr_id') == arr_id), None)
    if library is None or (series is None and any(e.get('connection_id') == conn['id'] for e in title_errors)):
        return _triage_refusal('sonarr_unavailable', f"{conn['name']} did not answer in full.", 502)
    if series is None:
        return _triage_refusal('not_in_sonarr', f"{conn['name']} no longer manages this series.", 404)
    try:
        rows, report = sources.list_torrents_detailed(cfg)
        client_checked = not report.get('instances_failed')
    except Exception as e:
        log.warning("Season pack: torrent listing failed: %s", e)
        rows, client_checked = [], False
    return jsonify({
        'status': 'success', 'connection_id': conn['id'], 'connection_name': conn['name'],
        'arr_id': arr_id, 'season': season, 'title': series.get('title') or '', 'year': series.get('year'),
        'library': library, 'packs': _client_season_packs(rows, series, season),
        # A client that didn't answer, or answered in part, may hold the pack.
        'client_checked': client_checked,
        'client_name': 'qui' if cfg.get('TORRENT_SOURCE') == 'qui' else 'qBittorrent',
    })


def _vs_library(release, library):
    """`{higher, same, lower, unknown: n}` — a release's quality against each library episode.

    Sonarr's own quality name for the release where it gave one, else the
    title's parse; `compare_release_quality` against each episode's file.
    """
    res, src = parse_quality_name(release.get('quality_name') or '')
    parsed = ({'resolution': res, 'source': src} if res
              else parse_release_info(release.get('title') or ''))
    out = {'higher': 0, 'same': 0, 'lower': 0, 'unknown': 0}
    for e in library:
        if e['has_file']:
            out[compare_release_quality(parsed, e['quality'])] += 1
    return out


@app.route('/api/workflows/season_pack/releases', methods=['POST'])
@require_auth
def workflows_season_pack_releases():
    """T25, step two — the season packs Sonarr's search returns, the singles' tracker first.

    Sonarr's season search (`fetch_release_matrix`, which drops Usenet, B14),
    kept to full-season releases of this season (`_release_in_scope`). Within
    that, a release on a tracker the page posted (the dead singles' own, where
    the pack usually is) leads, then Sonarr's own order, as Backfill's default
    ranking is. Nothing is dropped for being on another tracker.
    """
    cfg = db_load_config()
    data = request.json or {}
    target, refusal = _season_pack_target(cfg, data)
    if refusal:
        return refusal
    conn, arr_id, season = target
    trackers = [str(t)[:200] for t in (data.get('trackers') or [])[:10] if isinstance(t, str) and t.strip()]
    library = _season_library(cfg, conn['id'], arr_id, season) or []
    try:
        releases = fetch_release_matrix(cfg, 'sonarr', conn['id'], arr_id, season_number=season)
    except Exception as e:
        log.warning("Season pack: release search failed on %s: %s", conn['id'], e)
        return _triage_refusal('search_failed', f'Release search failed: {e}', 502)
    packs = []
    for r in releases:
        if not r.get('full_season') or not _release_in_scope(r, 'season', [], season=season):
            continue
        packs.append({**r, 'vs_library': _vs_library(r, library),
                      'preferred': any(tracker_matches_indexer(t, r.get('indexer') or '') for t in trackers)})
    packs.sort(key=lambda r: not r['preferred'])
    return jsonify({'status': 'success', 'releases': packs, 'searched': len(releases)})


@app.route('/api/workflows/season_pack/grab', methods=['POST'])
@require_auth
def workflows_season_pack_grab():
    """T25, step three — grab the pack and follow the download.

    B12's queue check first, scoped to the season's episodes, refused 409
    `already_queued` unless `force`. Then the grab, then a watch
    (`_start_pack_watch`) that follows the download and, once it's in the
    client, hands the replace dialog its hash. Nothing is force-imported: the
    library changes only through T22's replace, which the user confirms.
    """
    cfg = db_load_config()
    data = request.json or {}
    target, refusal = _season_pack_target(cfg, data)
    if refusal:
        return refusal
    conn, arr_id, season = target
    guid, indexer_id = data.get('guid') or '', data.get('indexer_id')
    if not guid or indexer_id is None:
        return _triage_refusal('bad_request', 'guid and indexer_id are required.', 400)
    library = _season_library(cfg, conn['id'], arr_id, season)
    if library is None:
        return _triage_refusal('sonarr_unavailable',
                               f"{conn['name']} did not list this season's episodes, so the download "
                               "couldn't be followed. Nothing was grabbed.", 502)
    episode_ids = [e['id'] for e in library]
    queue_checked = None
    if not data.get('force'):
        queued = queue_records_for_item(cfg, 'sonarr', conn['id'], arr_id,
                                        episode_ids=episode_ids or None, season_number=season)
        queue_checked = queued is not None
        if queued:
            titles = [q.get('title') for q in queued if q.get('title')]
            return jsonify({"status": "error", "code": "already_queued", "titles": titles[:5],
                            "message": f"Already in Sonarr's queue: {titles[0] if titles else 'this season'}"}), 409
    try:
        grab_release(cfg, 'sonarr', conn['id'], guid, indexer_id)
    except Exception as e:
        return _grab_failure(e, 'sonarr', guid)
    title = str(data.get('series_title') or '').strip()[:200]
    label = f"{title or 'Season'} · S{season:02d} pack"
    held = [e['id'] for e in library if e['has_file']]
    # Either page can open the dialog. Anything but Backfill is Triage, which is
    # what a bundle that predates the field sends from.
    workflow = 'backfill' if data.get('workflow') == 'backfill' else 'triage'
    job_id = _start_pack_watch(cfg, conn['id'], arr_id, season, label, held or episode_ids,
                               info_hash=_clean_token(data.get('info_hash'), limit=128),
                               series_title=title, workflow=workflow)
    return jsonify({'status': 'success', 'job_id': job_id, 'queue_checked': queue_checked})


@app.route('/api/workflows/import_check', methods=['POST'])
@require_auth
def workflows_import_check():
    """Report each item's current Sonarr/Radarr file id.

    Exists so a Triage rescan can finish visibly. Rescanning hands the file to
    the arr, which imports on its own schedule and reports nothing back, and the
    Triage row is built from the last audit — so the row used to sit there
    looking untouched until the watchdog eventually scanned, minutes later. The
    client snapshots these ids before the rescan and polls afterwards: an id
    that changed means the arr took the file, and the row can go.

    Deliberately the same primitive `force_import_files` confirms success with,
    for the same reason — the arr's command status is not trustworthy, but its
    own file id is. Stateless: the caller holds the baseline, so nothing here
    has to be remembered between requests.

    Two rules, each a Phase 9 fix:

    * **S08 — only a read that happened is `checked`.** The file id comes from
      `read_arr_file_id`, which raises on a failed read, rather than
      `get_arr_file_id`, which answered `None` — so a timeout used to come back
      `checked: true, file_id: null` and read as an import.
    * **T11 — a Sonarr row watches its own episodes, not the series.** The
      series' file ids move whenever Sonarr imports *any* episode of it, and a
      busy series retired a row whose file never landed. An item carrying
      `season` (and `episode`, or `episodes` for a multi-episode row; neither
      for a season pack) is answered with the file ids of those episodes,
      joined through `sonarr_episodes_by_file` once per series per request;
      a `None` join is `checked: false`. An item with no `season` — a browser
      bundle older than this — gets the series-wide reading it always did.

    Each result carries `scope`: `movie`, `episode`, `season` or `series`.
    """
    cfg   = db_load_config()
    items = (request.json or {}).get('items') or []
    if not items:
        return jsonify({"status": "error", "message": "No items provided"}), 400

    results, episode_lists = [], {}
    for item in items[:_IMPORT_CHECK_MAX]:
        key     = str(item.get('key') or '')
        service = str(item.get('service') or '')
        if service not in ('sonarr', 'radarr') or not item.get('connection_id') \
                or item.get('arr_id') is None:
            # Not something the arr can be asked about — the caller keeps
            # showing it until an audit clears it.
            results.append({"key": key, "file_id": None, "checked": False})
            continue
        season = item.get('season')
        by_episode = service == 'sonarr' and isinstance(season, int) and not isinstance(season, bool)
        try:
            if by_episode:
                fid, scope = _import_check_episode_files(cfg, item, episode_lists)
            else:
                fid = read_arr_file_id(cfg, service, item['connection_id'], item['arr_id'])
                scope = 'movie' if service == 'radarr' else 'series'
            results.append({"key": key, "file_id": fid, "checked": True, "scope": scope})
        except Exception as e:
            # `checked: false` is not `file_id: null` — one means "could not
            # ask", the other means "asked, and it holds no file". Collapsing
            # them would read an unreachable arr as a successful import.
            log.warning("Import check failed for a %s item (%s)", service, type(e).__name__)
            results.append({"key": key, "file_id": None, "checked": False})

    return jsonify({"status": "success", "results": results})


def _import_check_episode_files(cfg, item, episode_lists):
    """`(sorted episode-file ids, scope)` for the episodes one Sonarr row is about (T11).

    `episode_lists` caches `sonarr_episodes_by_file` per `(connection, series)`
    for the request. Raises when the series' episode list could not be read, so
    the caller reports `checked: false` rather than an empty answer.
    """
    series = (item['connection_id'], item['arr_id'])
    if series not in episode_lists:
        episode_lists[series] = sonarr_episodes_by_file(cfg, *series)
    by_file = episode_lists[series]
    if by_file is None:
        raise LookupError('episode list unavailable')
    season = item['season']
    listed = item.get('episodes')
    if isinstance(listed, list):
        wanted = {e for e in listed if isinstance(e, int) and not isinstance(e, bool)} or None
    elif isinstance(item.get('episode'), int) and not isinstance(item.get('episode'), bool):
        wanted = {item['episode']}
    else:
        wanted = None
    ids = sorted(fid for fid, eps in by_file.items()
                 if any(s == season and (wanted is None or e in wanted) for _, s, e in eps))
    return ids, ('season' if wanted is None else 'episode')


@app.route('/api/workflows/triage/resolve_groups', methods=['POST'])
@require_auth
def workflows_triage_resolve_groups():
    """Resolve each selected Triage torrent to everything its removal touches, live.

    Triage records keep one hash per path (the healthiest claimant), so sibling
    cross-seeds are invisible in the report and have to be asked of the client.
    The answer is `_removal_ownership`'s — **the same resolution the removal
    route re-runs at confirm** — so the modal shows exactly the decisions the
    server will hold it to.

    Per group member:

    * `shares_path` / `shares_with` — which other members hold one of its paths.
      Cross-seed topology is not uniform: a shared path (one file, several
      registrations) is broken by deleting it, a distinct hardlink is not.
    * `files` / `reason` — the server's file decision under "this torrent only"
      (the seed alone; `None` for other members, which that scope does not
      remove) and under "the whole group" (`_removal_file_decision`).

    And for the request: `checked` (false when a candidate's listing could not be
    read or the search was bounded — every decision then keeps files, and the
    modal says so before confirm), `unknown_listings`, `bounded`, and `missing`
    (selected hashes no longer in the client, which get an empty group).

    This returned HTTP 500 on every call with a seed in the client from `a96bb15`
    to Phase 9: Phase 7 changed `_cross_seed_group` to return a tuple and this
    caller, which no test called, kept iterating it.
    """
    data   = request.json or {}
    # Accepts a bare hash (every page before S05) or `{hash, instance_id}`.
    posted = []
    for raw in (data.get('hashes') or []):
        if isinstance(raw, dict) and raw.get('hash'):
            posted.append(sources.registration_key(raw.get('instance_id'), str(raw['hash'])))
        elif raw:
            posted.append(str(raw))
    posted = list(dict.fromkeys(posted))
    if not posted:
        return jsonify({"status": "error", "message": "No torrent hashes provided"}), 400
    cfg = db_load_config()
    try:
        rows = sources.list_torrents(cfg)
    except sources.SourceConnectionError as e:
        return jsonify({"status": "error", "message": str(e)}), 502

    keys, ambiguous, absent = _resolve_registrations(rows, posted)
    if ambiguous:
        return _ambiguous_registration_refusal(ambiguous)
    own = _removal_ownership(cfg, rows, keys)
    checked = not (own['unknown'] or own['bounded'])
    if not checked:
        log.warning("Triage resolve_groups: ownership not established — %d candidate listing(s) "
                    "unknown, search bounded: %s", own['unknown'], own['bounded'])

    # Enrich every unique group member with live details (seeding time, tracker
    # health) — one batched call across all resolved groups.
    seen, members_in = set(), []
    for g in own['groups'].values():
        for t in g:
            if _reg(t) not in seen:
                seen.add(_reg(t))
                members_in.append({'hash': t['hash'], 'instance_id': t.get('instance_id')})
    try:
        details = sources.fetch_torrent_details(cfg, members_in) if members_in else {}
    except Exception as e:
        log.warning("Triage resolve_groups: detail fetch failed: %s", type(e).__name__)
        details = {}

    out = {}
    for key in keys:
        group = own['groups'].get(key)
        if not group:
            out[key] = []
            continue
        everyone = {_reg(g) for g in group}
        members = []
        for t in group:
            member = _reg(t)
            det = details.get(member, {})
            listing = own['paths'].get(member) or []
            shares_with = sorted({o for p in listing for o in own['holders'].get(p, ())} - {member})
            one = _removal_file_decision(own, member, {key}) if member == key else (None, None)
            whole = _removal_file_decision(own, member, everyone)
            members.append({
                'reg':            member,
                'hash':           t['hash'],
                'instance_id':    t.get('instance_id'),
                'instance_name':  t.get('instance_name'),
                'name':           t.get('name') or '',
                'tracker':        t.get('tracker') or '',
                'size':           t.get('size') or 0,
                'seeding_time':   det.get('seeding_time'),
                'uploaded':       det.get('uploaded'),
                'tracker_health': det.get('tracker_health', 'unknown'),
                'tracker_msg':    det.get('tracker_msg', ''),
                'shares_path':    bool(shares_with),
                'shares_with':    shares_with,
                'files':          {'one': one[0], 'all': whole[0]},
                'reason':         {'one': one[1], 'all': whole[1]},
            })
        members.sort(key=lambda m: m['name'])
        out[key] = members

    return jsonify({
        "status":           "success",
        # Keyed by registration (S05) — the bare hash wherever a torrent is
        # registered once, which is every qbit install and every ordinary qui one.
        "groups":           {**{k: [] for k in absent}, **out},
        "missing":          absent,
        "checked":          checked,
        "unknown_listings": own['unknown'],
        "bounded":          own['bounded'],
    })


# ---------------------------------------------------------------------------
# Trumped workflow — PM-driven swap of a trumped release for its replacement.
# See prompts/TRUMP.md for the full design. auditorr never contacts a tracker:
# group resolution and deletion go through the client, search/grab through
# Sonarr/Radarr.
# ---------------------------------------------------------------------------

# A daily series names its episodes by air date rather than SxxExx, so the
# season token that normally identifies TV is absent and the release looks like
# a film. The service below is a *gate*, so guessing radarr for "Show.2024.01.05"
# would send the lookup to the wrong service and 404 rather than merely
# mis-rank — this recovers that one case at the cost of four lines.
_DAILY_DATE_RE = re.compile(r'\b(19|20)\d{2}[.\-_ ]\d{2}[.\-_ ]\d{2}\b')


def _trump_service_for(parsed, name=''):
    """Which arr service a parsed trump release belongs to."""
    if parsed.get('season') is not None:
        return 'sonarr'
    return 'sonarr' if _DAILY_DATE_RE.search(str(name or '')) else 'radarr'


def _trump_find_arr_item(cfg, parsed, titles=None, name=''):
    """Match a parsed release against managed arr titles (title + year aware).

    Exact first (diacritic/apostrophe-folded title keys, same as Triage), then
    the arrs' own **alternate titles** — non-English content is released under
    its original-language name while the arr stores the English one, and that
    field is authoritative precisely because it is how the arr matched the grab
    in the first place (TRIAGE T15, same primitives) — then a **soft fallback**
    ranked by shared title core, because a trump's new-release name often
    carries a stray season token or extra scene tokens the exact key match can't
    fold ('… Rides Again S01' vs the series 'The Paper Kite Rides Again')
    and a graded title match beats a hard 404.

    **Content type is a gate, not a sort key**, at every tier — TRIAGE T1's fix
    at its second call site. It used to be `sort(key=preferred first)` followed
    by `[0]`, which silently falls back to the wrong type whenever the right one
    has no rows: a same-titled film answering for a series, searched and grabbed
    on the wrong instance. Within the surviving rows, `rank_arr_candidates`
    replaces `[0]` so ties stop being broken by `normalize_arr_connections`
    emission order.
    """
    if titles is None:
        titles = fetch_arr_all_titles(cfg)
    service = _trump_service_for(parsed, name)

    keys  = title_match_keys(parsed['title'])
    exact = rank_arr_candidates(
        [t for t in titles if title_match_keys(t.get('title') or '') & keys],
        parsed, service=service)
    if exact:
        return exact[0]

    # Alias pass — kept strictly behind the canonical one, so an alias can only
    # ever rescue a release that would otherwise have matched nothing.
    alias_keys = set(with_title_aliases(keys, title_alias_keys(titles))) - keys
    if alias_keys:
        aliased = rank_arr_candidates(
            [t for t in titles if title_match_keys(t.get('title') or '') & alias_keys],
            parsed, service=service)
        if aliased:
            return aliased[0]

    # Soft fallback — best title-core overlap above a real floor.
    best, best_sim = None, 0.0
    for t in titles:
        if t.get('service') != service or not arr_year_ok(parsed, t):
            continue
        sim = title_soft_match(parsed['title'], t.get('title') or '')
        if sim > best_sim:
            best, best_sim = t, sim
    return best if best_sim >= 0.5 else None


# Client paths `search_release` will stat for one group. A season pack is a few
# dozen; this only bounds what a request can make the container stat.
_TRUMP_GROUP_PATHS_MAX = 2000
# Names of the releases being removed, which the search marks among the arr's
# results — the PM's titles plus the group's torrent names.
_TRUMP_OLD_TITLES_MAX = 200


def _trump_same_item(a, b):
    """True when two arr rows or summaries name the same item on the same instance."""
    return bool(a and b) and ((a.get('service'), a.get('connection_id'), a.get('arr_id'))
                              == (b.get('service'), b.get('connection_id'), b.get('arr_id')))


def _trump_item_summary(row):
    return {k: row.get(k) for k in ('service', 'connection_id', 'connection_name', 'arr_id',
                                    'title', 'year', 'title_slug')}


def _trump_item_label(row):
    year = row.get('year')
    return f"{row.get('title') or '?'}{f' ({year})' if year else ''}"


def _trump_items_from_paths(cfg, group_paths, parsed):
    """The arr items holding a trump group's bytes, joined by inode (TR7).

    Group paths are torrent-tree paths and media-index rows are library paths;
    the arr renames on import, so the two share **inodes, not names**. The
    join, chosen over the two alternatives ROADMAP Phase 7 lists:

    * reading the audit's `linked_paths` would deserialize the full `torrents`
      `file_results` row — the known RAM hotspot — on a wizard step;
    * a compact persisted row would describe the last audit rather than the live
      group, and add a write path for one endpoint;
    * so: stat the group, then stat index rows — **only those whose recorded
      `size` matches a group file**, because a hardlink shares its size. That
      turns ~3,600 stats on `fuse.shfs` into a handful. A row whose size is
      stale (a file edited in place) is missed and the title match answers
      instead, which is the degraded direction, never a wrong hit.

    Returns `{status, items, errors}`. `status` is `matched`, `no_match`,
    `group_unreadable` (no group path could be stat'ed) or `index_unavailable`.
    Each item is a summary plus the `file_ids` of its hit rows, ranked by
    `_arr_candidate_score` against the parsed release — stable, and **not
    gated**: the files are authoritative, and a year or service guess from a
    release name must not overrule them.
    """
    inodes = {(st.st_dev, st.st_ino): st.st_size
              for st in _trump_stat_paths(cfg, group_paths).values()
              if st is not None and st.st_ino}
    if not inodes:
        return {'status': 'group_unreadable', 'items': [], 'errors': []}
    try:
        # Rows and errors from one snapshot (S11): the accessor reads whichever
        # fetch landed last, which under concurrent requests need not be this one.
        index, errors = fetch_arr_media_index_result(cfg)
    except Exception as e:
        log.warning("Trump: media index unavailable for the path lookup: %s", e)
        return {'status': 'index_unavailable', 'items': [], 'errors': []}
    sizes = set(inodes.values())
    hits = {}
    for row in index:
        size = row.get('size')
        if size is not None and size not in sizes:
            continue
        try:
            st = os.stat(row.get('path') or '')
        except (OSError, ValueError):
            continue
        if st.st_ino and (st.st_dev, st.st_ino) in inodes:
            hits.setdefault((row.get('service'), row.get('connection_id'), row.get('arr_id')), []).append(row)
    ranked = sorted(hits.values(),
                    key=lambda rows: -max(_arr_candidate_score(r, parsed) for r in rows))
    items = [{**_trump_item_summary(rows[0]),
              'file_ids': sorted({r['file_id'] for r in rows
                                  if isinstance(r.get('file_id'), int)}),
              'files': len(rows)}
             for rows in ranked]
    return {'status': 'matched' if items else 'no_match', 'items': items, 'errors': errors}


@app.route('/api/workflows/trump/parse', methods=['POST'])
@require_auth
def workflows_trump_parse():
    """Extract old/new release titles from a pasted trump PM. Pure text parsing.

    `old_titles` is a list — a season-pack trump lists one trumped episode per
    line, all replaced by a single pack.
    """
    data = request.json or {}
    old_titles, new_title = parse_trump_pm(data.get('pm_text') or '')
    if not old_titles and not new_title:
        return jsonify({
            "status": "error",
            "message": "Could not find the “will be replaced by” phrase — paste the full PM or fill in the titles manually.",
        }), 422
    return jsonify({"status": "success", "old_titles": old_titles, "new_title": new_title})


# Phase 2's pre-filter bounds how many torrents get a per-torrent file listing —
# a sequential round trip each, in both backends. It is a *cost* bound and never
# a membership rule (TR2). Past the bound it falls back to size-exact and marks
# the group partial rather than narrowing silently.
_TRUMP_CANDIDATE_BOUND = 150
# A shared-path sibling carrying one extra file (a tracker-required .nfo, a
# different sample) differs in total size by a sliver of its payload.
_TRUMP_SIZE_TOLERANCE  = 0.01


def _trump_content_root(row):
    """`save_path/name` in posix form, or None — where a torrent's files live."""
    sp = str(row.get('save_path') or '').replace('\\', '/').rstrip('/')
    name = str(row.get('name') or '')
    return f'{sp}/{name}' if sp and name else None


def _trump_candidates(rows, seeds):
    """(candidates, prefilter) — the torrents whose file lists phase 2 fetches.

    A torrent is a near neighbour of a seed when their **content roots overlap**
    (equal, or one inside the other) or their sizes are within
    `_TRUMP_SIZE_TOLERANCE`. The first rule is what "same save_path" stands in
    for, and it is deliberately not that: in a category layout every film
    shares `/data/torrents/movies`, so save_path equality admits the whole
    category and trips the bound on every trump. Two torrents can only share a
    file path if one's files sit under the other's root. The size rule catches
    a sibling whose root was renamed or laid out without a subfolder.

    Past `_TRUMP_CANDIDATE_BOUND` this falls back to size-exact — the old rule —
    and reports `bounded`, which makes the group partial: a narrower search is
    a smaller answer, and it has to say so.
    """
    bound = _TRUMP_CANDIDATE_BOUND
    seed_regs = {_reg(s) for s in seeds}
    roots = [r for r in (_trump_content_root(s) for s in seeds) if r]

    def _near(r):
        if _reg(r) in seed_regs:
            return True
        root = _trump_content_root(r)
        if root and any(root == sr or root.startswith(sr + '/') or sr.startswith(root + '/')
                        for sr in roots):
            return True
        size = r.get('size') or 0
        return any(abs(size - (s.get('size') or 0)) <= _TRUMP_SIZE_TOLERANCE * (s.get('size') or 0)
                   for s in seeds)

    widened = [r for r in rows if _near(r)]
    if len(widened) <= bound:
        return widened, {'candidates': len(widened), 'bound': bound, 'bounded': False}
    sizes = {s['size'] for s in seeds}
    exact = [r for r in rows if _reg(r) in seed_regs or r['size'] in sizes]
    return exact, {'candidates': len(exact), 'widened': len(widened), 'bound': bound, 'bounded': True}


def _cross_seed_group(rows, paths_map, seeds):
    """(group, components, unknown) — everything a delete of `seeds` touches.

    **Membership is the transitive closure over shared file paths**, not "shares
    a path with the seed", and payload size plays no part (TR2). Every member is
    deleted *with its files*, so a torrent sharing a path with any member is
    harmed whether or not it shares one with the seed; and a sibling carrying
    one extra `.nfo` shares every file that matters while differing in size.

    `paths_map` is {registration key: [paths] | None} (S05 — the same torrent on
    two instances holds two sets of bytes and answers twice). **`None` is
    "could not ask"** and a candidate in that state cannot be placed, so it is
    counted in `unknown` — the group may be missing it, which is TR1c. **`[]` is
    an answer**: the client says the torrent holds no files, so it has nothing on
    disk to share or to lose, and it is not counted. The caller refuses outright
    when a *seed's* own listing is unusable either way.

    `components` lists member registration keys per connected payload, in seed
    order, so a caller can count each payload once. Each group row gains a
    sorted `paths`.
    """
    if isinstance(seeds, dict):
        seeds = [seeds]
    by_reg = {_reg(r): r for r in rows}
    holders = {}
    for r in rows:
        for p in paths_map.get(_reg(r)) or []:
            holders.setdefault(p, []).append(_reg(r))
    seen, components = set(), []
    for s in seeds:
        if _reg(s) in seen or _reg(s) not in by_reg:
            continue
        seen.add(_reg(s))
        comp, stack = [], [_reg(s)]
        while stack:
            key = stack.pop()
            comp.append(key)
            for p in paths_map.get(key) or []:
                for other in holders.get(p, ()):
                    if other not in seen:
                        seen.add(other)
                        stack.append(other)
        components.append(comp)
    group = [{**by_reg[key], 'paths': sorted(paths_map.get(key) or [])}
             for comp in components for key in comp]
    unknown = sum(1 for r in rows if _reg(r) not in seen and paths_map.get(_reg(r)) is None)
    return group, components, unknown


def _trump_resolve_group(cfg, rows, seed_keys):
    """Phase 2's expansion — shared by `resolve_group` and `execute`'s re-verify.

    `seed_keys` are **registration keys** (S05), already resolved by the route.

    Returns a dict whose `status` is `ok`, `no_seeds` (none of the seeds is in
    the client) or `seed_unknown` (a seed's own listing could not be used).

    A seed whose listing is `None` *or* `[]` refuses the whole request: there is
    no honest degraded answer for a seed, only a smaller one. Its group would
    collapse to the seed alone, and deleting that torrent's files leaves every
    cross-seed sibling registered and seeding on top of the hole — silently, in
    the default configuration, reported as a successful one-torrent group.

    Logs counts only, never names or hashes: the log ring reaches
    `/api/debug/report`.
    """
    by_reg = {_reg(r): r for r in rows}
    wanted = list(dict.fromkeys(seed_keys))
    seeds = [by_reg[k] for k in wanted if k in by_reg]
    if not seeds:
        return {'status': 'no_seeds'}
    candidates, prefilter = _trump_candidates(rows, seeds)
    paths_map = sources.fetch_torrent_file_paths(cfg, candidates)
    unusable = [s for s in seeds if not paths_map.get(_reg(s))]
    if unusable:
        log.warning("Trump: refusing to resolve — no file listing for %d of %d seed(s)",
                    len(unusable), len(seeds))
        return {'status': 'seed_unknown', 'unknown_seeds': len(unusable), 'seeds': len(seeds)}

    group, components, unknown = _cross_seed_group(candidates, paths_map, seeds)
    by_member = {_reg(g): g for g in group}
    # One payload per connected component, however many registrations stand
    # on it; the largest member is the payload plus any extra sidecar.
    total_size = sum(max((by_member[k].get('size') or 0) for k in comp) for comp in components)
    partial = bool(unknown) or prefilter['bounded']
    if partial:
        log.warning("Trump: group resolved partial — %d of %d candidate listing(s) unknown, "
                    "pre-filter bounded: %s", unknown, len(candidates), prefilter['bounded'])
    link_check = _trump_link_state(cfg, group)
    return {
        'status':           'ok',
        'seeds':            seeds,
        'missing_seeds':    len(wanted) - len(seeds),
        'group':            group,
        'total_size':       total_size,
        'partial':          partial,
        'unknown_listings': unknown,
        'prefilter':        prefilter,
        'link_check':       link_check,
    }


def _trump_stat_paths(cfg, client_paths):
    """`{client path: os.stat_result | None}` for torrent-client file paths.

    The client names files in its own filesystem, and **neither source backend
    remaps a per-torrent file listing** — `_qbit` joins the client's raw
    `save_path`, `_qui` joins `_norm_torrent`'s, and only `fetch_file_map`
    applies `REMOTE_PATH` → `LOCAL_PATH`. So the swap happens here, exactly once:
    twice and every `stat` misses, never and every `stat` misses too. A path
    that cannot be stat'ed — not visible to the container, a mapping the user
    has not configured — is `None`, which is an unknown and never a safe answer.
    Read-only: `/data` is never written.
    """
    remote, local = cfg.get('REMOTE_PATH', ''), cfg.get('LOCAL_PATH', '')
    out = {}
    for p in client_paths:
        if p in out:
            continue
        try:
            out[p] = os.stat(sources.remap_path(p, remote, local))
        except (OSError, ValueError):
            out[p] = None
    return out


def _trump_link_state(cfg, group):
    """Does anything outside this group still hold each member's bytes? (TR3)

    The confirm screen's whole safety argument for `delete_files=True` was
    "your library hardlinks survive", and nothing checked it; M1 measured a few
    percent of one library's torrent-tree files at `st_nlink == 1`. Every distinct
    path in the **whole group** is stat'ed and grouped by `(st_dev, st_ino)`:
    *own* is how many distinct group paths sit on an inode, *outside* is
    `st_nlink − own`. A file is True when outside > 0, False when it is 0 — this
    group holds the only links — and None when its `stat` failed or came back
    odd (no inode number, fewer links than the group's own paths).

    A member is False if any file is False; otherwise None if any is None or it
    has no paths; otherwise True. **False outranks None outranks True**: a known
    destruction beats an unknown, and an unknown never renders as safe.

    True means *a link outside this group exists*, not "the library copy
    exists" — a distinct-hardlink cross-seed counts, and correctly survives. It
    is also only as good as the group: a shared-path sibling the resolution
    missed adds no link, but a distinct-hardlink one it missed reads as outside.
    The inode grouping is sound on `fuse.shfs` because shfs synthesizes inodes
    consistently (M1, F8 dead); anywhere it is not, the odd `stat` degrades.

    Sets `hardlinked` and `only_copy_bytes` on each member in place and returns
    the group-wide summary, each inode counted once.
    """
    stats = _trump_stat_paths(cfg, [p for m in group for p in (m.get('paths') or [])])
    own = {}
    for st in stats.values():
        if st is not None and st.st_ino:
            key = (st.st_dev, st.st_ino)
            own[key] = own.get(key, 0) + 1

    def _file_state(st):
        if st is None or not st.st_ino:
            return None
        outside = st.st_nlink - own[(st.st_dev, st.st_ino)]
        return None if outside < 0 else outside > 0

    verdict = {p: _file_state(st) for p, st in stats.items()}
    only_copy = {}
    for p, v in verdict.items():
        if v is False:
            only_copy[(stats[p].st_dev, stats[p].st_ino)] = stats[p].st_size
    for m in group:
        states = [verdict[p] for p in (m.get('paths') or [])]
        if any(s is False for s in states):
            m['hardlinked'] = False
        elif not states or any(s is None for s in states):
            m['hardlinked'] = None
        else:
            m['hardlinked'] = True
        mine = {(stats[p].st_dev, stats[p].st_ino): stats[p].st_size
                for p in (m.get('paths') or []) if verdict[p] is False}
        m['only_copy_bytes'] = sum(mine.values())
    return {
        'only_copy_files': len(only_copy),
        'only_copy_bytes': sum(only_copy.values()),
        'unchecked_files': sum(1 for v in verdict.values() if v is None),
    }


def _trump_pick_row(row):
    """Trim a live torrent row to the fields the candidate picker needs."""
    return {
        'reg':           _reg(row),
        'hash':          row.get('hash'),
        'name':          row.get('name') or '',
        'tracker':       row.get('tracker') or '',
        'size':          row.get('size') or 0,
        'instance_id':   row.get('instance_id'),
        'instance_name': row.get('instance_name'),
        'match_score':   row.get('match_score'),
        'match':         row.get('match'),
        'pm_tracker':    row.get('pm_tracker', False),
        'exact':         row.get('exact', False),
        'replacement':   row.get('replacement', False),
    }


@app.route('/api/workflows/trump/resolve_group', methods=['POST'])
@require_auth
def workflows_trump_resolve_group():
    """Resolve the trumped release(s) to their full cross-seed group(s), live.

    Two phases on one endpoint. **Phase 1** (no `seed_hashes`): for each old
    title, every torrent that clears the title gate, the PM's tracker's first
    (`status: needs_pick`, `rank_trumped_candidates`, TR20), the best one named
    by `auto`. **`auto` is a suggestion, not a match**: with the trumped release
    not in the client it is the closest other release of the title. The page
    goes on by itself only where that candidate is `exact` (TR31) and asks
    otherwise. `new_title` is optional and keeps a replacement already in the
    client from being suggested for deletion; `replacement_held` lists those
    that are there. **Phase 2** (with `seed_hashes`): take the seeds and expand
    each into its cross-seed group, by shared file paths alone (TR2). Audit
    records keep one hash per path, so siblings are enumerated live from the
    client, not from records.
    """
    data = request.json or {}
    old_titles = data.get('old_titles')
    if not old_titles:
        single = str(data.get('old_title') or '').strip()
        old_titles = [single] if single else []
    old_titles = [str(t).strip() for t in old_titles if str(t).strip()]
    if not old_titles:
        return jsonify({"status": "error", "message": "old_titles is required"}), 400
    cfg = db_load_config()
    try:
        rows = sources.list_torrents(cfg)
    except sources.SourceConnectionError as e:
        return jsonify({"status": "error", "message": str(e)}), 502

    seed_hashes = [str(h).strip() for h in (data.get('seed_hashes') or []) if str(h).strip()]
    indexer     = str(data.get('indexer') or '').strip()
    new_title   = str(data.get('new_title') or '').strip()[:500]

    # Phase 1 — rank candidates per title; the user confirms the seed set.
    if not seed_hashes:
        picks = []
        try:
            for title in old_titles:
                auto, ranked = rank_trumped_candidates(rows, title, indexer, new_title)
                picks.append({
                    'title':      title,
                    # A registration key — the bare hash wherever a torrent is
                    # registered once, which is every qbit install (S05).
                    'auto':       _reg(auto) if auto is not None else None,
                    'candidates': [_trump_pick_row(c) for c in ranked],
                })
            held = [_trump_pick_row(r)
                    for r in trump_replacements_held(rows, new_title, old_titles, indexer)]
        finally:
            # Every title after the first re-reads the same names from the cache
            # (TR11); nothing needs them once the request is answered.
            release_match_cache_clear()
        return jsonify({"status": "needs_pick", "picks": picks, "replacement_held": held})

    # Phase 2 — expand the confirmed seeds into their full cross-seed groups.
    # A failed instance has already refused above, deliberately *not* as
    # `partial`: a sibling living on an instance that did not answer is
    # invisible rather than narrowed, and no acknowledgement makes that safe.
    seed_keys, ambiguous, _absent = _resolve_registrations(rows, seed_hashes)
    if ambiguous:
        return _ambiguous_registration_refusal(ambiguous)
    res = _trump_resolve_group(cfg, rows, seed_keys)
    if res['status'] == 'no_seeds':
        return jsonify({
            "status": "error",
            "message": "None of the selected torrents are still in the client — re-run the search.",
        }), 404
    if res['status'] == 'seed_unknown':
        return jsonify({
            "status": "error",
            "message": f"Could not read the file list for {res['unknown_seeds']} of the {res['seeds']} "
                       "selected torrent(s), so their cross-seed groups cannot be resolved. "
                       "Check that the torrent client is reachable and try again.",
        }), 502
    group = res['group']

    try:
        details = sources.fetch_torrent_details(cfg, group)
    except Exception as e:
        log.warning("Trump: torrent detail fetch failed: %s", e)
        details = {}
    for g in group:
        g['reg'] = _reg(g)
        det = details.get(g['reg'], {})
        g['uploaded']       = det.get('uploaded')
        g['seeding_time']   = det.get('seeding_time')
        g['tracker_health'] = det.get('tracker_health', 'unknown')
        g['tracker_msg']    = det.get('tracker_msg', '')
        g['pm_tracker']     = bool(indexer) and tracker_matches_indexer(g.get('tracker') or '', indexer)
    # The replacement sharing the old release's files is in the group by its
    # paths, and a removal with files would delete it (TR31). The page has no
    # picker step between this answer and its button, so it's told outright.
    held = {_reg(r) for r in trump_replacements_held(group, new_title, old_titles)}
    for g in group:
        g['replacement'] = g['reg'] in held
    group.sort(key=lambda g: g['name'])
    return jsonify({
        "status":           "success",
        "torrents":         group,
        "total_size":       res['total_size'],
        "partial":          res['partial'],
        "unknown_listings": res['unknown_listings'],
        "prefilter":        res['prefilter'],
        "link_check":       res['link_check'],
    })


@app.route('/api/workflows/trump/search_release', methods=['POST'])
@require_auth
def workflows_trump_search_release():
    """Find the replacement release in Sonarr/Radarr's release search.

    **Which arr item** is decided from the confirmed group's own files first
    (TR7, what `TRUMP.md` step 4 specified): `group_paths` are the client paths
    phase 2 returned, joined to the arrs' media index by inode. The title match
    is the fallback for a group that resolves to nothing. Where a path hit and a
    title hit disagree the endpoint says so (409 `arr_item_conflict`) rather
    than picking, and the wizard re-asks with the user's `arr_item`. A path hit
    also yields the library file ids a trump's import watch is scoped to (TR9).

    Then every release the arr returned, ranked by `rank_trump_replacements`:
    the indexer the PM came from first, the exact normalized name pre-selected
    (release names are effectively unique ids). Always returns the arr deep
    link as a manual fallback.
    """
    data      = request.json or {}
    new_title = str(data.get('new_title') or '').strip()
    indexer   = str(data.get('indexer') or '').strip()
    if not new_title:
        return jsonify({"status": "error", "message": "new_title is required"}), 400
    cfg    = db_load_config()
    parsed = parse_release_info_for_path(new_title)
    # The titles and their errors from one snapshot (S11). "Fetch, then read the
    # accessor, in this request" was a sequential contract; another request's
    # refresh could land between the two and describe a list nobody received.
    titles, arr_errors = fetch_arr_all_titles_result(cfg)
    title_item = _trump_find_arr_item(cfg, parsed, titles=titles, name=new_title)

    group_paths = [p for p in (data.get('group_paths') or []) if isinstance(p, str) and p]
    lookup = (_trump_items_from_paths(cfg, group_paths[:_TRUMP_GROUP_PATHS_MAX], parsed)
              if group_paths else {'status': 'no_group', 'items': [], 'errors': []})
    for e in lookup['errors']:
        if not any((e.get('connection_id'), e.get('partial')) == (a.get('connection_id'), a.get('partial'))
                   for a in arr_errors):
            arr_errors.append(e)
    path_items = lookup['items']
    title_path = next((p for p in path_items if _trump_same_item(p, title_item)), None)
    choice     = data.get('arr_item') if isinstance(data.get('arr_item'), dict) else None

    item, resolved_by, library_file_ids = None, None, []
    if choice:
        chosen = next((p for p in path_items if _trump_same_item(p, choice)), None)
        if chosen is not None:
            item, library_file_ids = chosen, chosen['file_ids']
        elif _trump_same_item(title_item, choice):
            item = title_item
        else:
            return jsonify({"status": "error",
                            "message": "That Sonarr/Radarr item is not one of the matches for this group — "
                                       "search again."}), 400
        resolved_by = 'choice'
    elif path_items and title_item is not None and title_path is None:
        # Two independent answers to "which item is this", and they differ. The
        # files say one thing and the new release's name another — a renamed
        # title, a remake, a second instance. Picking either silently is how a
        # trump ends in the wrong grab, so the user decides.
        return jsonify({
            "status": "error", "code": "arr_item_conflict",
            "path_item":  path_items[0], "path_items": path_items,
            "title_item": _trump_item_summary(title_item),
            "arr_errors": arr_errors,
            "message": f"Your library files for this group belong to “{_trump_item_label(path_items[0])}”, "
                       f"but the new release's name matches “{_trump_item_label(title_item)}”. "
                       "Choose which one to search.",
        }), 409
    elif path_items:
        item = title_path or path_items[0]
        library_file_ids, resolved_by = item['file_ids'], 'path'
    elif title_item is not None:
        item, resolved_by = title_item, 'title'
    if item is None:
        # "No arr knows this title" and "an arr could not be asked" are the same
        # empty list, and they are not the same answer — telling a user to add a
        # title their arr is already managing is how a trump ends in the wrong
        # grab (TR7). Say which one happened.
        if arr_errors:
            names = ', '.join(e.get('name') or e.get('connection_id') or '?' for e in arr_errors)
            return jsonify({
                "status": "error",
                "arr_errors": arr_errors,
                "message": f"Could not check whether “{parsed['title'] or new_title}” is managed — "
                           f"{names} did not answer. Fix the connection and retry rather than "
                           f"adding the title again.",
            }), 502
        return jsonify({
            "status": "error",
            "arr_errors": [],
            "message": f"No Sonarr/Radarr entry matches “{parsed['title'] or new_title}” — add the title to an arr first, then retry.",
        }), 404

    conn = next((c for c in normalize_arr_connections(cfg)
                 if c['id'] == item.get('connection_id')), None)
    prefix = '/movie/' if item.get('service') == 'radarr' else '/series/'
    fallback_url = ''
    if conn:
        fallback_url = (link_base(conn) + prefix
                        + (item.get('title_slug') or str(item.get('arr_id') or '')))

    try:
        if item['service'] == 'radarr':
            releases = fetch_release_matrix(cfg, 'radarr', item['connection_id'], item['arr_id'])
        elif parsed['episode'] is not None:
            releases = fetch_release_matrix(cfg, 'sonarr', item['connection_id'], item['arr_id'],
                                            file_path=new_title)
        elif parsed['season'] is not None:
            releases = fetch_release_matrix(cfg, 'sonarr', item['connection_id'], item['arr_id'],
                                            season_number=parsed['season'])
        else:
            return jsonify({
                "status": "error",
                "message": "Could not determine season/episode from the new release name.",
                "fallback_url": fallback_url,
            }), 422
    except Exception as e:
        return jsonify({"status": "error", "message": f"Release search failed: {e}",
                        "fallback_url": fallback_url}), 502

    # Every release the arr returned, the PM's tracker first, so the user can
    # always browse to the one they came for; only an exact name is
    # pre-selected, because the fuzzy score cannot tell a REPACK from the
    # release it trumped — see `rank_trump_replacements`. The PM's indexer is a
    # priority and never a filter: a release not yet listed on that tracker is
    # not a dead end. `old_titles` — the PM's and the group's own names — is
    # how the trumped release, often still cached on an indexer, is told apart.
    old_titles = [str(t)[:500] for t in (data.get('old_titles') or [])[:_TRUMP_OLD_TITLES_MAX]
                  if isinstance(t, str) and t.strip()]
    release, candidates = rank_trump_replacements(releases, new_title, indexer, old_titles)
    # 4b's flag, rendered (Phase 14): name the instance the grab goes to and
    # every other one holding this payload, as Triage's T2 chip does. Named here
    # rather than re-derived on the page from `path_items`, because which entry
    # was chosen is this endpoint's decision.
    others = [{'connection_id': p.get('connection_id'),
               'connection_name': p.get('connection_name') or p.get('connection_id') or '',
               'arr_id': p.get('arr_id'), 'title': p.get('title') or ''}
              for p in path_items if not _trump_same_item(p, item)]
    return jsonify({
        "status":          "success",
        "release":         release,
        "candidates":      candidates,
        "candidate_count": len(releases),
        "service":         item['service'],
        "connection_id":   item['connection_id'],
        "connection_name": ((conn or {}).get('name') or item.get('connection_name')
                            or item['connection_id']),
        "arr_item_others": others,
        "arr_id":          item['arr_id'],
        "arr_title":       item.get('title') or '',
        "arr_year":        item.get('year'),
        "fallback_url":    fallback_url,
        # A match found *despite* an unreachable instance is still worth
        # flagging: the instance that did not answer may hold a better one.
        "arr_errors":      arr_errors,
        "resolved_by":     resolved_by,
        # The library files the trumped release was imported as — the scope a
        # trump's import watch may force-import over (TR9). Only ever from the
        # path join: a title match knows the item, not which of its files.
        "library_file_ids": library_file_ids,
        "path_lookup":     lookup['status'],
        "path_items":      path_items,
        # 4b's UI half, as a payload flag: more than one instance holds this
        # payload. Unreachable on the reference install (M4), so it is tested by
        # fixture rather than rendered blind.
        "arr_item_ambiguous": len(path_items) > 1,
    })


def _trump_reverify(cfg, items, data, seen=None):
    """Re-resolve the posted group and compare. None to proceed, else `(payload, status)`.

    `seen`, a dict, receives the live listing it compared against as `rows`:
    the removal's outcome check needs to know what was there before.

    `execute` runs it twice when it grabs (Phase 12): before the grab, so a
    refused group grabs nothing, and again before the removal, because the
    replacement is now in the client and one saved on the old torrents' paths
    joins the group.

    * **Identical** — proceed.
    * **Shrunk, or a hash the client no longer holds** — 409 `group_changed`.
    * **Grown** — also 409 `group_changed`. Decided by the user (2026-09-13):
      deleting only the posted hashes leaves the newcomer registered on top of
      deleted files (TR1's harm, recreated), and deleting it too removes a
      torrent nobody was shown. A grown group is new information about what
      will be touched, and TRUMPED §1 says that is seen before acting;
      re-resolving costs one click.
    * **Partial** — 409 `partial` unless `acknowledge_partial`.
    * **Any member holds the only copy** — 409 `only_copy` unless
      `acknowledge_only_copy`.

    A failed instance or an unusable seed listing is a 502, never a partial:
    those are not narrowed answers but missing ones. Seeds are the posted
    `seed_hashes` (the torrents the group was built from) when they are part
    of the posted set, else every posted registration — with the confirmed
    seeds, a member that stopped sharing the payload drops out and is caught as
    shrunk. Membership is compared by **registration key** (S05): the same
    release on two instances is two members, and comparing hashes would read the
    pair as one and miss a group that really changed.
    """
    try:
        rows = sources.list_torrents(cfg)
    except sources.SourceConnectionError as e:
        return {"status": "error", "message": str(e)}, 502
    if seen is not None:
        seen['rows'] = rows
    posted_keys, ambiguous, absent = _resolve_registrations(
        rows, [_reg(i) for i in items])
    if ambiguous:
        body, status = _ambiguous_registration_refusal(ambiguous)
        return body.get_json(), status
    # A posted key the client no longer lists stays in the set, so the group
    # comparison below sees it gone and refuses. Dropping it would make a
    # vanished torrent look like agreement.
    posted = set(posted_keys) | set(absent)
    seed_keys, _amb, _miss = _resolve_registrations(
        rows, [str(x) for x in (data.get('seed_hashes') or [])])
    seeds = [k for k in seed_keys if k in posted]
    res = _trump_resolve_group(cfg, rows, seeds or sorted(posted))
    if res['status'] == 'seed_unknown':
        return {
            "status": "error",
            "message": "Could not re-read the file list of the selected torrent(s) just before "
                       "removing them, so nothing was removed. Check that the torrent client is "
                       "reachable and try again.",
        }, 502

    group = {_reg(g) for g in res.get('group') or []}
    added, missing = len(group - posted), len(posted - group)
    if added or missing:
        log.warning("Trump: refusing execute — the group changed since it was confirmed "
                    "(%d added, %d gone)", added, missing)
        parts = ([f"{added} torrent{'s' if added != 1 else ''} joined it"] if added else []) + \
                ([f"{missing} {'are' if missing != 1 else 'is'} no longer part of it"] if missing else [])
        return {
            "status": "error", "code": "group_changed", "added": added, "missing": missing,
            "message": f"The cross-seed group changed since you confirmed it — {' and '.join(parts)}. "
                       "Nothing was grabbed or removed. Check the group again before removing it.",
        }, 409

    if res['partial'] and not data.get('acknowledge_partial'):
        return {
            "status": "error", "code": "partial",
            "unknown_listings": res['unknown_listings'], "prefilter": res['prefilter'],
            "message": "The group could not be fully checked just now, so a cross-seed sharing "
                       "these files may be missing from it. Nothing was removed.",
        }, 409

    only = [g for g in res['group'] if g.get('hardlinked') is False]
    if only and not data.get('acknowledge_only_copy'):
        return {
            "status": "error", "code": "only_copy",
            "only_copy_bytes": res['link_check']['only_copy_bytes'],
            "only_copy_files": res['link_check']['only_copy_files'],
            "torrents": [{'reg': _reg(g), 'hash': g['hash'], 'name': g.get('name') or '',
                          'only_copy_bytes': g.get('only_copy_bytes') or 0} for g in only],
            "message": "Nothing outside this group holds some of these files — removing it "
                       "destroys the only copy. Nothing was removed.",
        }, 409
    return None


# S09 (the 2026-09-10 outside review), Trumped's half — an execute is one
# operation. Recorded here before anything acts, on `_gen_jobs`' pattern: in
# memory, swept by age and count. It outlives nothing but the process, which is
# enough for what it is for: a double submit, and a retry of a request whose
# answer never arrived.
_trump_operations = {}
_trump_operations_lock = threading.Lock()
_TRUMP_OP_TTL = 3600      # a finished operation replays for an hour
_TRUMP_OPS_KEPT = 20      # and at most this many finished ones are kept, newest first


def _sweep_trump_operations(now):
    """Callers hold `_trump_operations_lock`. A running operation is never swept."""
    finished = sorted((op for op in list(_trump_operations.values()) if op.get('finished_at')),
                      key=lambda op: op['finished_at'], reverse=True)
    for i, op in enumerate(finished):
        if i >= _TRUMP_OPS_KEPT or now - op['finished_at'] > _TRUMP_OP_TTL:
            _trump_operations.pop(op['id'], None)


def _clean_token(value, limit=64):
    """A client-sent id: letters, digits, `-` and `_`, at most `limit`; else None."""
    s = str(value or '').strip()
    return s if re.fullmatch(rf'[A-Za-z0-9_-]{{1,{limit}}}', s) else None


class _TrumpStages:
    """What an execute did, stage by stage, for the page to render (S09)."""
    ORDER = ('reverify', 'queue_check', 'grab', 'remove', 'watch')

    def __init__(self):
        self._by_stage = {}
        self.acted = False   # a grab or a removal was attempted

    def set(self, stage, status, message, **extra):
        self._by_stage[stage] = {'stage': stage, 'status': status, 'message': message, **extra}

    def failed(self):
        return any(s['status'] == 'failed' for s in self._by_stage.values())

    def as_list(self):
        return [self._by_stage[s] for s in self.ORDER if s in self._by_stage]


@app.route('/api/workflows/trump/execute', methods=['POST'])
@require_auth
def workflows_trump_execute():
    """Grab the replacement, then remove the confirmed group via the client.

    Either half may be absent. With no release, this only removes and the user
    grabs through the arr deep link. **With no `hashes`, this is a grab** (TR4),
    and needs no ALLOW_CLIENT_DELETE: the flag gates the *removal*, not the
    request. It used to gate everything, so in the default configuration a user
    could run the whole page, watch it find the exact release, and get
    a 403 — while Backfill grabs freely, because grabbing is not destructive.

    **Grab first, then remove** — the user's decision 3 (a), 2026-09-15. The
    order was remove, then grab, and a grab that failed after the delete
    answered 200 with `removed 3, grabbed false`: the old payload gone and
    nothing on its way (S09). Both arrs' `ReleaseController` await
    `DownloadReport` before answering, so a grab that returned has been handed to
    the download client. A failed grab removes nothing; a removal that fails
    after a good grab is reported with the old torrents still in the client —
    the safe failure. The group is resolved again between the two, because a
    replacement saved on the old torrents' paths joins the group, and removing
    it with its files would delete the replacement.

    **An execute is one operation** (S09). The page mints `operation_id` when the
    user confirms and resends it on a retry, and it is recorded before anything
    acts. The same id while it runs is 409 `in_progress`; once the operation has
    acted, its stored answer comes back with `replayed: true` and nothing acts
    again — B12's queue check sees only a download the arr has already queued,
    so two submits inside that window grabbed twice. A refusal before anything
    acted frees the id, since answering it (acknowledging a partial group)
    carries the same confirmation forward. A request with no id — a page from
    before it — proceeds as it always did.

    Every answer that acted carries `stages` — reverify, queue_check, grab,
    remove, watch — each `done`, `failed` or `skipped` with its message.
    """
    cfg   = db_load_config()
    data  = request.json or {}
    items = [{'hash': str(i.get('hash') or ''), 'instance_id': i.get('instance_id')}
             for i in (data.get('hashes') or []) if i.get('hash')]
    release  = data.get('release') or {}
    grabbing = bool(release.get('guid') and data.get('service'))
    if not items and not grabbing:
        return jsonify({"status": "error",
                        "message": "Nothing to do — no torrents to remove and no release to grab."}), 400
    if items and not cfg.get('ALLOW_CLIENT_DELETE'):
        return jsonify({
            "status": "error",
            "message": "Client deletion is disabled — enable it in Config → Torrent Source first.",
        }), 403

    op_id = _clean_token(data.get('operation_id'))
    if op_id is None:
        log.info("Trump execute: no operation id (a page from before it existed) — not replay-protected")
    else:
        now = time.time()
        with _trump_operations_lock:
            _sweep_trump_operations(now)
            op = _trump_operations.get(op_id)
            if op and op['status'] == 'running':
                return jsonify({"status": "error", "code": "in_progress", "operation_id": op_id,
                                "message": "This swap is already running — its result will show "
                                           "here when it finishes. Nothing was done twice."}), 409
            if op:
                log.info("Trump execute: operation replayed, nothing acted again")
                payload, code = op['response']
                return jsonify({**payload, "replayed": True}), code
            _trump_operations[op_id] = {'id': op_id, 'status': 'running', 'started_at': now}

    stages = _TrumpStages()
    try:
        payload, code = _trump_execute(cfg, data, items, release, grabbing, stages)
    except Exception as e:
        log.exception("Trump execute stopped part-way")
        payload, code = ({"status": "error", "message": f"The swap stopped part-way: {e}",
                          "stages": stages.as_list()}, 500)
    payload = {**payload, "operation_id": op_id}
    if op_id is not None:
        with _trump_operations_lock:
            if stages.acted:
                _trump_operations[op_id] = {'id': op_id, 'status': 'finished',
                                            'finished_at': time.time(), 'response': (payload, code)}
            else:
                _trump_operations.pop(op_id, None)
    return jsonify({**payload, "replayed": False}), code


def _triage_rows_gone(regs):
    """`[[row key, was a dead seed], …]`: the Triage rows of the last audit that
    left with these registrations, for a removal made on another page.

    Trumped and Prune remove torrents Triage may be counting (a trumped release
    is a dead seed once its tracker drops it), and only the last audit knows
    which. Without this the sidebar's badge kept counting them until the next
    scan. Read from the compact row; none, or a failure, only leaves the badge
    to that scan. The keys hold infohashes, so they go to the page and never in
    a log line."""
    regs = set(regs)
    if not regs:
        return []
    try:
        with db_read_snapshot() as snap:
            if not db_has_file_results('triage', conn=snap):
                return []
            rows = db_load_file_results('triage', conn=snap)
        not_imported, dead_seeds, dead_reg = triage_row_keys(rows)
    except Exception as e:
        log.warning("Could not read which Triage rows a removal took (%s)", type(e).__name__)
        return []
    return [[k, k in dead_seeds] for k in sorted((not_imported | dead_seeds | dead_reg) & regs)]


def _trump_remove(cfg, items, before, stages):
    """Remove the confirmed group with its files, and say what left the client.

    Returns `(removed, error, gone)`, where `removed` counts registrations the
    client no longer lists (`_removal_outcomes`, S09), not what was submitted,
    and `gone` is their keys with any that had already left. The
    stage used to read "Removed N torrent(s)" from the submitted count, so the
    same release on two qui instances read as removed while one stayed
    registered on the deleted files (CODE_REVIEW_2026-09-27 CR2, TRUMPED TR22).
    Triage's route has reported per registration since S09; this is the same
    check. `removed` is also what Rounds credits.
    """
    regs, _ambiguous, absent = _resolve_registrations(before, [_reg(i) for i in items])
    regs = regs + absent
    error = ''
    try:
        sources.remove_torrents(cfg, items, delete_files=True)
    except sources.SourceConnectionError as e:
        error = str(e)
    outcomes = _removal_outcomes(cfg, regs, before)
    removed = sum(1 for o in outcomes.values() if o == 'removed')
    left = sum(1 for o in outcomes.values() if o in ('still_listed', 'unknown'))
    of = f"{removed} of {len(regs)}"
    if error:
        stages.set('remove', 'failed',
                   f"Could not remove the old torrents ({error}). " +
                   (f"{of} left the client; the rest are still in it — remove them there."
                    if removed else "They are still in your client — remove them there."))
    elif left:
        stages.set('remove', 'failed',
                   f"Removed {of} torrent(s). {left} could not be confirmed gone from your "
                   "client — check it, and remove any that are still there with their files.",
                   code='removal_unconfirmed')
    else:
        stages.set('remove', 'done', f"Removed {removed} torrent(s) and their files")
    gone = [k for k, o in outcomes.items() if o in ('removed', 'already_gone')]
    return removed, error, gone


def _trump_queue_split(queued, items, release):
    """`(blocking, other_ids)` for an item's queue records before a grab (TR33).

    The check exists to stop a second download of the replacement, and it
    refused over anything the arr's queue held for the title. A finished
    download the arr won't import (not an upgrade) stays there for good, so one
    left over from another release refused every swap of that movie.

    Passed over: the torrents being removed, and a finished download waiting on
    its import that is positively another release, by name and by hash. One still
    downloading blocks whatever it's called, and so does one that can't be told
    apart (a page that posts no title). `other_ids` are the downloads the import
    watch must never take for this grab, whether or not they block.
    """
    removing = {str(i['hash']).upper() for i in items}
    want = _release_name_key(str(release.get('title') or ''))
    info_hash = str(release.get('info_hash') or '').upper()
    blocking, other_ids = [], set()
    for r in queued:
        did  = str(r.get('downloadId') or '').upper()
        name = _release_name_key(str(r.get('title') or ''))
        going = bool(did) and did in removing
        other = bool(did and want and name) and name != want and did != info_hash
        if going or other:
            other_ids.add(did)
        if not (going or (other and queue_record_waiting(r))):
            blocking.append(r)
    return blocking, other_ids


def _trump_execute(cfg, data, items, release, grabbing, stages):
    """The stages of one execute, in order. Returns `(payload, status)`."""
    service = data.get('service')
    arr_id = data.get('arr_id')
    arr_id = arr_id if isinstance(arr_id, int) and not isinstance(arr_id, bool) else None
    arr_name = 'Sonarr' if service == 'sonarr' else 'Radarr'

    # TR5 — the last honest verification point is server-side, immediately before
    # anything acts. The wizard's group can be minutes old: a tab left open, a
    # cross-seed script adding a registration, a torrent rechecked into a
    # different path. The expansion is re-run from the confirmed seeds and must
    # land on exactly the posted set — before the grab, so a refused group grabs
    # nothing.
    live = {}
    if items:
        refusal = _trump_reverify(cfg, items, data, seen=live)
        if refusal is not None:
            return refusal
        stages.set('reverify', 'done', f"The group of {len(items)} torrent(s) is as you confirmed it")
    else:
        stages.set('reverify', 'skipped', "Nothing to remove")

    # B12's advisory queue check, before anything acts: the replacement already
    # in the arr's queue — the arr having grabbed it from RSS on its own, or a
    # submit from another tab — is refused unless `force`. A queue that cannot be
    # read does not block, and the answer says it was not checked. It is read
    # under `force` too: what it held before the grab is what the import watch
    # must not mistake for the replacement (TR33).
    queue_checked, other_ids = None, set()
    force = bool(data.get('force'))
    if grabbing and arr_id is not None:
        season = data.get('season_number')
        season = season if isinstance(season, int) and not isinstance(season, bool) else None
        episode_ids = None
        if service == 'sonarr':
            # Scoped to the episodes of the library files being replaced (CR8,
            # TRUMPED TR23). With no scope `queue_records_for_item` falls back to
            # the whole series, so any unrelated episode downloading refused the
            # swap as already queued. With none at all, it is not checked.
            sets = _watch_episode_sets(cfg, data.get('connection_id'), arr_id,
                                       _int_list(data.get('library_file_ids')))
            episode_ids = sorted({e for s in sets or [] for e in s}) or None
        unscoped = service == 'sonarr' and episode_ids is None and season is None
        if unscoped:
            queued = None
        else:
            queued = queue_records_for_item(
                cfg, service, data.get('connection_id'), arr_id,
                episode_ids=episode_ids, season_number=season)
        blocking, other_ids = _trump_queue_split(queued or [], items, release)
        queue_checked = None if force else queued is not None
        if blocking and not force:
            titles = [q.get('title') for q in blocking if q.get('title')]
            return {"status": "error", "code": "already_queued", "titles": titles[:5],
                    "message": f"Already in {arr_name}'s queue: {titles[0] if titles else 'this item'}. "
                               "Nothing was removed or grabbed."}, 409
        stages.set('queue_check', 'done' if queue_checked else 'skipped',
                   "Grab anyway" if force
                   else f"Not already in {arr_name}'s queue" if queue_checked
                   else (f"Could not tell which episodes this replaces, so {arr_name}'s queue "
                         "was not checked") if unscoped
                   else f"Could not read {arr_name}'s queue, so it was not checked")
    else:
        stages.set('queue_check', 'skipped', "Grab anyway" if grabbing and force
                   else "Nothing to check")

    # The grab. Its answer echoes the posted release and carries no download id
    # (`ReleaseResource`, both arrs); the download's identity is the search
    # result's `infoHash`, which the page sends and the import watch uses.
    grabbed, grab_error = None, ''
    if grabbing:
        stages.acted = True
        try:
            grab_release(cfg, service, data.get('connection_id'),
                         release['guid'], release.get('indexer_id'))
            grabbed = True
            stages.set('grab', 'done', "The replacement was handed to the download client")
        except Exception as e:
            grabbed, grab_error = False, str(e)
            stages.set('grab', 'failed', f"The grab failed: {grab_error}")
    else:
        stages.set('grab', 'skipped', "No replacement was chosen")

    removed, removal_error, left_client = 0, '', []
    if items and grabbed is False:
        stages.set('remove', 'skipped', "Nothing was removed, because the grab failed — the old "
                                        "torrents and their files are untouched.")
    elif items:
        # Resolved again after the grab: the replacement is in the client now.
        refusal = _trump_reverify(cfg, items, data, seen=live) if grabbed else None
        if refusal is not None:
            body, _status = refusal
            if body.get('code') == 'group_changed':
                removal_error = ("The group changed after the grab — a replacement saved on the old "
                                 "torrents' files joins it, and removing them with their files would "
                                 "delete it.")
            else:
                removal_error = body.get('message') or 'The group could not be checked again.'
            stages.set('remove', 'failed',
                       f"{removal_error} The old torrents are still in your client — remove them "
                       "there, keeping their files if the replacement shares them.",
                       code=body.get('code'))
        else:
            stages.acted = True
            removed, removal_error, left_client = _trump_remove(
                cfg, items, live.get('rows') or [], stages)
    else:
        stages.set('remove', 'skipped', "Nothing to remove")

    # Credit the swap on the Rounds prize layer. Trumped is counted at execute
    # time: the swap trades one release for another, so the audit that follows
    # the import sees a library in much the same shape and has nothing to infer
    # the action from. A grab with nothing removed is not a swap and pays nothing,
    # and a replayed operation never reaches here.
    if removed:
        try:
            db_update_meta('ns_progress',
                           lambda p: rounds.record_trump(p, torrents=removed))
        except Exception as e:
            log.warning("Could not record trump on Rounds progress: %s", e)

    # TR9 — the grab is followed by the same import watch Backfill uses, scoped
    # to the library files the trumped release was imported as, which only the
    # path lookup knows (`library_file_ids`), and correlated by the release's
    # info hash (S07). The re-audit waits for an observed import (TR10).
    watch_job_id = None
    if grabbed and arr_id is not None and data.get('connection_id'):
        watch_job_id = _start_import_watch(
            cfg, service, data['connection_id'], arr_id,
            title=str(data.get('arr_title') or ''),
            file_ids=_int_list(data.get('library_file_ids')), source='trump',
            info_hash=_clean_token(release.get('info_hash'), limit=128),
            ignore_ids=other_ids)
        stages.set('watch', 'done', f"Following the download into {arr_name}")
    else:
        stages.set('watch', 'skipped', "Nothing to follow" if not grabbed
                   else f"No {arr_name} item to follow the download into")
        if removed:
            # Nothing to follow: the watchdog's entry point, not a direct scan, so
            # the deferral and debounce every other client action gets apply here.
            nudge_watchdog('trumped torrents removed via the client')
    log.info("Trump execute: grabbed=%s, removed %d/%d torrent(s), watching import=%s",
             grabbed, removed, len(items), bool(watch_job_id))
    status = 'success' if not stages.failed() else ('partial' if grabbed or removed else 'failed')
    return {"status": status, "removed": removed, "requested": len(items),
            "grabbed": grabbed, "grab_error": grab_error, "removal_error": removal_error,
            "queue_checked": queue_checked, "watch_job_id": watch_job_id,
            "triage_gone": _triage_rows_gone(left_client),
            "stages": stages.as_list()}, 200


# T5's ordering. When a torrent's files earn different verdicts the row takes the
# one whose action deletes least: `library_unknown` says "do not act on this until
# the arr answers", `import_pending` says "rescan", `superseded` offers a delete for
# a copy the library already beats, and `not_in_library` is the bucket that invites
# one. A season pack with one episode the arr is waiting to import is not junk
# because its other nine are unmatched.
_TRIAGE_LEAST_DESTRUCTIVE = ('library_unknown', 'import_pending', 'superseded', 'not_in_library')


def _triage_pick_instance(rows, parsed):
    """`(winner, rivals)` among ranked arr rows for one release (T2).

    `rows` come ranked by `rank_arr_candidates`. The winner is the first, except
    where another **instance** ties it on that ranking and holds a file of the
    same quality as the release while the first does not: a 1080p and a 4K
    Sonarr both hold the episode, and the honest comparison — and the right
    place to send a rescan or a force import — is the instance whose file
    matches. That is TRIAGE T2's third ranking criterion ("prefer the instance
    whose file most closely matches"). Rows from the winner's own instance never
    reorder, so a single-instance install gets the ranker's answer unchanged.

    `rivals` is the first row from each *other* instance that also matched — the
    ambiguity the row says out loud rather than resolving silently.
    """
    if not rows:
        return None, []
    winner = rows[0]
    if 'file_quality_name' in winner and \
            compare_release_quality(parsed, winner.get('file_quality_name') or '') != 'same':
        top = _arr_candidate_score(winner, parsed)
        winner = next((r for r in rows[1:]
                       if r.get('connection_id') != winner.get('connection_id')
                       and _arr_candidate_score(r, parsed) == top
                       and compare_release_quality(parsed, r.get('file_quality_name') or '') == 'same'),
                      winner)
    rivals, seen = [], {winner.get('connection_id')}
    for r in rows:
        if r.get('connection_id') not in seen:
            seen.add(r.get('connection_id'))
            rivals.append(r)
    return winner, rivals


def _triage_row_episodes(parsed_videos, season):
    """The sorted episode numbers a Triage row's videos hold, or None.

    None unless every video names an episode of `season`: a pack with an extra
    that has no episode number, or one spanning seasons, has no honest list.
    The row's title reads this, because it used to name its representative
    file's episode, so a season pack read as one episode beside "2 of 6 files".
    """
    if season is None or not parsed_videos:
        return None
    numbers = {p['episode'] for p in parsed_videos}
    if None in numbers or any(p['season'] != season for p in parsed_videos):
        return None
    return sorted(numbers)


# T21's fold, safest answer first. Any `higher` keeps the row under Higher (the
# pack upgrades something, and a rescan lets the arr take only the upgrades);
# then `same`, the only bucket Force import is offered in, and it sends only
# those episodes; then `unknown`; `lower` only when every episode is lower,
# which is when a delete loses nothing and *All cross-seeds* is pre-selected.
_QUALITY_FOLD = ('higher', 'same', 'unknown', 'lower')


def _fold_row_quality(library, compared):
    """A row's quality comparison over every video it holds (T21), in place.

    `compared` is `[(path, classified)]` for each video with a library match.
    `_library_payload` compares one video, `chosen`, with its own library file,
    and a pack's other episodes can sit against better or worse ones: Sonarr
    upgrades a season episode by episode as it airs. Force import posted every
    path on the row, so a pack whose largest episode was `same` could write a
    1080p file over an episode the library held at 2160p, the downgrade Triage
    never forces. `force_paths` is now the `same` videos alone.
    """
    per = [(path, compare_release_quality(c['parsed'], c['match'].get('file_quality_name') or ''),
            c['match'].get('file_quality_name') or '') for path, c in compared]
    cmps = {cmp for _, cmp, _ in per}
    library['quality_cmp'] = next(q for q in _QUALITY_FOLD if q in cmps)
    if len(cmps) > 1:
        library['quality_spread'] = {q: sum(1 for _, cmp, _ in per if cmp == q)
                                     for q in _QUALITY_FOLD if q in cmps}
    qualities = list(dict.fromkeys(q for _, _, q in per if q))
    if len(qualities) > 1:
        library['qualities'] = qualities
    library['force_paths'] = [path for path, cmp, _ in per if cmp == 'same']


def _display_group(name):
    """The release group as the release spells it (`SbR`, not `sbr`), or ''."""
    tag = _release_group_tag(name)
    if not tag:
        return ''
    lead = re.match(r'\s*\[([^\]]{1,20})\]', name)
    if lead and re.sub(r'[^a-z0-9]', '', lead.group(1).lower()) == tag:
        return lead.group(1).strip()
    root, ext = posixpath.splitext(name)
    tail = (root if ext.lower() in _VIDEO_EXTS else name).rsplit('-', 1)[-1].strip()
    if re.sub(r'[^a-z0-9]', '', tail.lower()) == tag:
        return tail
    # A group read from a trailing metadata block (`… English - Encoder GRP)`).
    return next((w for w in reversed(re.findall(r'[^\W_]+', name)) if w.lower() == tag), tag)


def _mark_season_packs(items):
    """T22 — which rows can replace their season in the library, and which to pick.

    A row can when, before live health, it is a superseded Sonarr match with a
    hash and a season: the library holds these episodes and the client holds the
    torrent. Rows of one series' season share a `season_key`. Where two or more
    do, every one carries `season_pick`, the registration of the one to
    consolidate on, and the pick carries `season_pick_reason`. The order:
    the better release (`release_quality_rank`); then the one already supplying
    more of the library (the files its row doesn't list); then more episodes.
    Quality comes first because Sonarr ranks it first: consolidating on the lower
    pack invites Sonarr to upgrade the season again. A tie on all three picks
    nothing, because a pick has to rest on something.
    """
    seasons = {}
    for item in items:
        lib = item.get('library') or {}
        season = (item.get('parsed') or {}).get('season')
        if ((item.get('verdict_alternatives') or {}).get('other') != 'superseded'
                or lib.get('service') != 'sonarr' or not item.get('hash') or season is None
                or lib.get('arr_id') is None or not lib.get('connection_id')):
            continue
        item['season_key'] = f"{lib['connection_id']}|{lib['arr_id']}|{season}"
        seasons.setdefault(item['season_key'], []).append(item)

    def _in_library(i):
        return max(0, (i.get('torrent_files') or i['file_count']) - i['file_count'])

    criteria = (('quality', lambda i: release_quality_rank(i.get('parsed') or {})),
                ('library', _in_library),
                ('episodes', lambda i: len(i.get('episodes') or [])))
    for rows in seasons.values():
        if len(rows) < 2:
            continue
        ranked = sorted(rows, key=lambda i: tuple(f(i) for _, f in criteria), reverse=True)
        best, runner = ranked[0], ranked[1]
        reason = next((name for name, f in criteria if f(best) != f(runner)), None)
        for i in rows:
            i['season_pick'] = best['reg'] if reason else None
        if reason:
            best['season_pick_reason'] = reason


def _triage_refusal(code, message, status, **extra):
    return jsonify({'status': 'error', 'code': code, 'message': message, **extra}), status


def _replace_label(numbers):
    """'E01' or 'E01–E02' for the episodes one file holds."""
    numbers = sorted(numbers)
    first = f'E{numbers[0]:02d}'
    return first if len(numbers) == 1 else f'{first}–E{numbers[-1]:02d}'


def _replace_torrent(cfg, data):
    """The torrent a replace imports from, read live: `((row, reg, listing), None)` or `(None, refusal)`.

    **The torrent is the live listing's row**, and the row is what the file
    listing is asked for (T23): qui roots each file at the save path it's
    handed, and a bare `{hash, instance_id}` rooted every file at `/`. A hash
    posted with no instance (the season-pack watch knows only the download's
    hash) resolves to its one registration, or refuses as ambiguous (S05).
    Refuses for the torrent gone from the client or an instance that didn't
    answer, a torrent not known to be complete (hardlinking a file still being
    written puts a partial file in the library, DEDUPE F6's hazard), and a file
    list that didn't load.
    """
    h, iid = str(data.get('hash') or '').strip(), data.get('instance_id')
    try:
        rows, report = sources.list_torrents_detailed(cfg)
    except Exception as e:
        log.warning("Triage replace: torrent listing failed: %s", e)
        return None, _triage_refusal('client_unavailable', 'The torrent client did not answer.', 502)
    regs, ambiguous, _absent = _resolve_registrations(rows, [sources.registration_key(iid, h)])
    if ambiguous:
        return None, _ambiguous_registration_refusal(ambiguous)
    row = next((r for r in rows if regs and _reg(r) == regs[0]), None)
    if row is None:
        if report.get('instances_failed'):
            return None, _triage_refusal('client_unavailable',
                                         'A torrent client instance did not answer, so auditorr cannot check this torrent.', 502)
        return None, _triage_refusal('not_in_client', 'This torrent is no longer in your client.', 409)
    reg = regs[0]
    if sources.torrent_complete(row.get('progress'), row.get('completion_on')) is not True:
        return None, _triage_refusal('incomplete',
                                     'This torrent is not known to be complete, and a file still being written must not go into the library.', 409)
    listing = sources.fetch_torrent_file_paths(cfg, [row]).get(reg)
    if not listing:
        return None, _triage_refusal('listing_unavailable', "The client didn't return this torrent's file list.", 502)
    return (row, reg, listing), None


def _replace_lookup_folder(row, listing):
    """Where the arr looks the files up: the torrent's own folder, or '' for none.

    A multi-file torrent's content path is its own folder unless it was added
    without one (then it's the save path, a category folder, whose listing
    identifies nothing). `_scan_target`'s rule, the second segment below
    LOCAL_PATH, assumes a category folder, so on a flat layout it names one
    episode's file and the rest of the pack is never listed.
    """
    content = row.get('content_path') or ''
    return content if (len(listing) > 1 and content
                       and _norm_abs(content) != _norm_abs(row.get('save_path') or '')) else ''


def _judge_replace(entry, lib, st_pack, parsed, file_id, episode_ids):
    """Settle one plan entry against the library file it would go over.

    Sets `action`, and `replaces` and `cmp` once both files were stat'ed: see
    `_triage_replace_plan` for what each action means. An unknown (no index row,
    a file that can't be stat'ed) is `skip · unchecked`, never lossless.
    """
    try:
        st_lib = os.stat(lib['path']) if lib else None
    except (OSError, ValueError):
        st_lib = None
    if lib is None or st_pack is None or st_lib is None or not st_lib.st_ino:
        entry.update(action='skip', reason='unchecked')
        return
    cmp = compare_release_quality(parsed, lib.get('file_quality_name') or '')
    lib_file = posixpath.basename(str(lib.get('path') or '').replace('\\', '/'))
    entry['replaces'] = {
        'file_id':  file_id,
        'file':     lib_file,
        # Who still holds a linked file's other copy, as the dialog names it.
        'group':    _display_group(lib_file),
        'quality':  lib.get('file_quality_name') or '',
        'linked':   st_lib.st_nlink > 1,
        'episode_ids': episode_ids,
    }
    entry['cmp'] = cmp
    if (st_lib.st_dev, st_lib.st_ino) == (st_pack.st_dev, st_pack.st_ino):
        entry.update(action='already')
    elif cmp in ('higher', 'same') or st_lib.st_nlink > 1:
        entry.update(action='replace')
    else:
        entry.update(action='unseeded')


def _plan_summary(entries):
    """`counts` per action, and `downgrades`: lower-or-unknown releases replacing a
    library file, lossless only because that file has another link."""
    counts = {}
    for e in entries:
        counts[e['action']] = counts.get(e['action'], 0) + 1
    return {'counts': counts,
            'downgrades': sum(1 for e in entries if e['action'] == 'replace' and e.get('cmp') not in ('higher', 'same'))}


def _movie_replace_plan(cfg, data):
    """What force-importing one release over a Radarr movie's file would do, read live (T26).

    T22's plan for a movie, under T22's and T24's rules. Radarr holds one file
    per movie, so one entry imports: the largest of the videos Triage matched to
    this movie, which the page posts by file name as `files` (the row's
    `library.match_files`). Every other video is `skip · extra`: a featurette,
    or a collection's other films, which match movies of their own and must
    never go over this one. Samples are left out, as for a pack. Without
    `files`, only a torrent with one video is planned. Where the largest
    candidate is unknown (one couldn't be stat'ed), they're all `unchecked`.

    The movie's file id is read from Radarr now (the raising reader: could not
    ask refuses), and its path and quality from the media index row holding
    that id. An index older than Radarr's last import has no such row, which is
    `unchecked`, as a stat that fails is.
    """
    conn_id = str(data.get('connection_id') or '')
    try:
        arr_id = int(data.get('arr_id'))
    except (TypeError, ValueError):
        arr_id = None
    if not str(data.get('hash') or '').strip() or not conn_id or arr_id is None:
        return None, _triage_refusal('bad_request', 'A force import needs the torrent and the Radarr movie it goes into.', 400)
    conn = next((c for c in normalize_arr_connections(cfg, service='radarr') if c['id'] == conn_id), None)
    if conn is None:
        return None, _triage_refusal('unknown_connection', 'That Radarr connection is no longer configured.', 404)

    got, refusal = _replace_torrent(cfg, data)
    if refusal:
        return None, refusal
    row, reg, listing = got

    try:
        file_id = read_arr_file_id(cfg, 'radarr', conn_id, arr_id)
        index, errors = fetch_arr_media_index_result(cfg)
    except Exception as e:
        log.warning("Triage force import: %s did not answer: %s", conn_id, e)
        return None, _triage_refusal('radarr_unavailable', f"{conn['name']} did not answer.", 502)
    if any(e.get('connection_id') == conn_id for e in errors):
        return None, _triage_refusal('radarr_unavailable', f"{conn['name']} did not answer in full.", 502)
    held = [r for r in index if r.get('connection_id') == conn_id and r.get('service') == 'radarr'
            and r.get('arr_id') == arr_id]
    lib = next((r for r in held if file_id and r.get('file_id') == file_id), None)

    videos = [p for p in listing
              if posixpath.splitext(p)[1].lower() in _VIDEO_EXTS and not _is_sample_path(p)]
    if not videos:
        return None, _triage_refusal('no_video', 'This torrent holds no video to import.', 409)
    files = {str(f) for f in (data.get('files') or [])}
    candidates = [p for p in videos if posixpath.basename(p.replace('\\', '/')) in files] if files else videos
    if not candidates:
        return None, _triage_refusal('not_matched',
                                     "None of this torrent's videos is the one Triage matched to this movie.", 409)
    stats = _trump_stat_paths(cfg, candidates)
    known = len(candidates) == 1 or (files and all(stats.get(p) for p in candidates))
    main = max(candidates, key=lambda p: (stats[p].st_size if stats.get(p) else -1, p)) if known else None

    release = row.get('name') or ''
    named = next((r for r in held if r.get('title')), None)
    parsed_release = parse_release_info_for_path(release) if release else {}
    title = (named or {}).get('title') or parsed_release.get('title') or ''
    year = (named or {}).get('year') or parsed_release.get('year')
    label = f'{title} ({year})' if title and year else title or 'the movie'

    entries = []
    for path in sorted(videos):
        base = posixpath.basename(path.replace('\\', '/'))
        parsed = parse_release_info_for_path(f"{release}/{base}" if release else base)
        entry = {'path': path, 'file': base, 'episodes': [], 'episode_ids': [], 'replaces': None,
                 'label': label if path == main else base, 'quality': parsed['quality_label']}
        entries.append(entry)
        if path not in candidates:
            entry.update(action='skip', reason='extra')
        elif main is None:
            entry.update(action='skip', reason='unchecked')
        elif path != main:
            entry.update(action='skip', reason='extra')
        elif not file_id:
            entry.update(action='add')
        else:
            _judge_replace(entry, lib, stats.get(path), parsed, file_id, [])

    return {
        'service': 'radarr', 'reg': reg, 'hash': str(data.get('hash')).strip(), 'instance_id': row.get('instance_id'),
        'connection_id': conn_id, 'connection_name': conn['name'], 'arr_id': arr_id, 'title': label,
        'release': release, 'folder': _replace_lookup_folder(row, listing), 'entries': entries,
        **_plan_summary(entries),
    }, None


def _triage_replace_plan(cfg, data):
    """What replacing a season's library files with one pack would do, read live (T22).

    A body with `service: 'radarr'` is a movie's force import instead
    (`_movie_replace_plan`, T26); without one it's Sonarr, as every caller
    before T26 posts it.

    Returns `(plan, None)` or `(None, refusal)`. Every input is asked for now,
    not read off the audit: the pack's registration and completeness from the
    client, its file list from the client, the series' episodes from Sonarr, and
    the library files from the media index, then `stat` on both sides.

    One entry per video of the pack in the row's season, each with an `action`:

    * `replace` — Sonarr's file for exactly these episodes is swapped for the
      pack's. Always for a release at the same quality or better. For a lower one
      (or one whose quality couldn't be compared) **only when the library file
      has another hardlink** (`st_nlink > 1`): the better bytes then stay on disk
      in the torrent that holds them, so nothing is lost. That's the case the
      user brought: a season Sonarr assembled at 2160p before the profile was
      lowered to save space.
    * `add` — Sonarr holds no file for these episodes.
    * `already` — the library file *is* the pack's (one inode).
    * `unseeded` (T24) — a lower release (or one whose quality couldn't be
      compared) over a library file with **no** other link. Replacing it deletes
      that file, and the episode gains a seed. The user's trade, not auditorr's:
      a library seeded at lower quality over one unseeded at higher. Imported
      only when the confirm posts `include_unseeded`, which the dialog's switch
      sets, off by default.
    * `skip`, with a `reason`: `unchecked` (a file that couldn't be stat'ed: an
      unknown is never lossless), `split` (Sonarr holds these episodes in a
      different split of files, and replacing one file recycles every episode
      of it, amendment 1), `not_in_series`, `unparsed`.

    The torrent is read by `_replace_torrent`, which says what it refuses.
    Here, besides: an unknown connection, or a Sonarr read that failed.
    """
    if data.get('service') == 'radarr':
        return _movie_replace_plan(cfg, data)
    h = str(data.get('hash') or '').strip()
    conn_id = str(data.get('connection_id') or '')
    try:
        arr_id, season = int(data.get('arr_id')), int(data.get('season'))
    except (TypeError, ValueError):
        arr_id = season = None
    if not h or not conn_id or arr_id is None or season is None:
        return None, _triage_refusal('bad_request',
                                     'A replace needs the torrent, and the Sonarr series and season it covers.', 400)
    conn = next((c for c in normalize_arr_connections(cfg, service='sonarr') if c['id'] == conn_id), None)
    if conn is None:
        return None, _triage_refusal('unknown_connection', 'That Sonarr connection is no longer configured.', 404)

    got, refusal = _replace_torrent(cfg, data)
    if refusal:
        return None, refusal
    row, reg, listing = got
    iid = row.get('instance_id')

    episodes = sonarr_series_episodes(cfg, conn_id, arr_id)
    try:
        index, errors = fetch_arr_media_index_result(cfg)
    except Exception as e:
        log.warning("Triage replace: media index unavailable: %s", e)
        index, errors = None, []
    if episodes is None or index is None or any(e.get('connection_id') == conn_id for e in errors):
        return None, _triage_refusal('sonarr_unavailable', f"{conn['name']} did not answer in full.", 502)

    by_number = {e['episode']: e for e in episodes if e['season'] == season and e['episode'] is not None}
    held_by_file = {}
    for e in episodes:
        if e['file_id']:
            held_by_file.setdefault(e['file_id'], set()).add((e['season'], e['episode']))
    library = {r['file_id']: r for r in index
               if r.get('connection_id') == conn_id and r.get('service') == 'sonarr'
               and r.get('arr_id') == arr_id and r.get('file_id')}

    videos = [p for p in listing
              if posixpath.splitext(p)[1].lower() in _VIDEO_EXTS and not _is_sample_path(p)]
    stats = _trump_stat_paths(cfg, videos)
    release = row.get('name') or ''
    entries = []
    for path in sorted(videos):
        base = posixpath.basename(path.replace('\\', '/'))
        file_season, numbers = season_episodes_from_name(base)
        if file_season is not None and file_season != season:
            continue
        parsed = parse_release_info_for_path(f"{release}/{base}" if release else base)
        entry = {'path': path, 'file': base, 'episodes': numbers,
                 'label': _replace_label(numbers) if numbers else base,
                 'quality': parsed['quality_label'], 'episode_ids': [], 'replaces': None}
        entries.append(entry)
        if not numbers:
            entry.update(action='skip', reason='unparsed')
            continue
        eps = [by_number.get(n) for n in numbers]
        if any(e is None for e in eps):
            entry.update(action='skip', reason='not_in_series')
            continue
        entry['episode_ids'] = [e['id'] for e in eps]
        file_ids = {e['file_id'] for e in eps if e['file_id']}
        if not file_ids:
            entry.update(action='add')
            continue
        fid = file_ids.pop()
        if file_ids or held_by_file.get(fid) != {(season, n) for n in numbers}:
            entry.update(action='skip', reason='split')
            continue
        _judge_replace(entry, library.get(fid), stats.get(path), parsed, fid,
                       [e['id'] for e in episodes if e['file_id'] == fid])

    if not entries:
        return None, _triage_refusal('no_episodes', f'This torrent holds no episode of season {season}.', 409)
    return {
        'service': 'sonarr', 'reg': reg, 'hash': h, 'instance_id': iid,
        'connection_id': conn_id, 'connection_name': conn['name'], 'arr_id': arr_id, 'season': season,
        'release': release, 'folder': _replace_lookup_folder(row, listing), 'entries': entries,
        **_plan_summary(entries),
    }, None


@app.route('/api/workflows/triage')
@require_auth
def workflows_triage():
    """Classify every problem torrent into an actionable verdict (phase 1).

    Covers two candidate sets: not-imported torrents, and imported torrents
    whose audit-time tracker check flagged the torrent as unregistered.

    Verdicts (priority order):
      dead_seed       — imported AND tracker-dead: deleting via the client is
                        lossless (the library hardlink keeps the data)
      unregistered    — not imported, tracker no longer registers the torrent
      superseded      — the library already has this title (possibly different quality)
      import_pending  — title is managed by Sonarr/Radarr but has no library file
      not_in_library  — title matches nothing in any Arr instance

    Torrents the client says are still downloading are **not** candidates: an
    unfinished payload is not-imported by definition and was being reported as
    junk (T4). The filter lives in `_is_not_imported_torrent`, so this endpoint,
    the compact `triage` row's predicate and the sidebar badge's count all move
    together.

    Two-phase contract: this endpoint answers from audit-time data only — no
    torrent-client calls — so the page renders immediately. Each item carries
    `verdict_alternatives` (its verdict under live health working/unregistered/
    other; None = drop as recovered); the client then re-verifies hashes in
    batches via /triage/verify and applies the alternatives, converging on
    exactly what the old single-shot endpoint returned.
    """
    cfg = db_load_config()
    # Compact working set persisted by the audit (the only records the filters
    # below can select). Databases whose last audit predates the subset row
    # fall back to the full torrent list until the next scan.
    # Pinned: the presence check and the read it decides are two reads, and a
    # publish landing between them serves a row from the generation the check
    # did not see (S04).
    with db_read_snapshot() as snap:
        if db_has_file_results('triage', conn=snap):
            torrent_files = db_load_file_results('triage', conn=snap)
        else:
            torrent_files = db_load_file_results('torrents', conn=snap)
    not_imported  = [f for f in torrent_files if _is_not_imported_torrent(f)]
    # Dead seeds: fully imported but the tracker no longer registers the
    # torrent (flag captured at audit time). Deleting these via the client is
    # lossless — the hardlinked library copy keeps the data alive.
    dead_seeds = [f for f in torrent_files
                  if f.get('imported') and not f.get('excluded')
                  and f.get('status') != 'Orphaned'
                  and f.get('tracker_health') == 'unregistered']

    # Group files by torrent **registration** — verdicts are per torrent, not per
    # file, and a torrent on two qui instances is two torrents here (S05). The key
    # is the hash wherever there is one registration of it; `count_triage_items`
    # groups the same way, or the badge disagrees with the page.
    groups = {}
    for f in not_imported:
        key = torrent_record_key(f) or f['path']
        g = groups.setdefault(key, {
            'hash':          f.get('hash') or '',
            'instance_id':   f.get('instance_id'),
            'files':         [],
            'total_size':    0,
            'trackers':      set(),
            'imported':      False,
            # Audit-time health/msg: the phase-1 answer until live verify lands
            'stored_health': f.get('tracker_health') or 'unknown',
            'stored_msg':    f.get('tracker_msg') or '',
        })
        g['files'].append(f)
        g['total_size'] += f['size']
        g['trackers'].update(t for t in (f.get('trackers') or []) if t != 'None')
    for f in dead_seeds:
        key = torrent_record_key(f) or f['path']
        existing = groups.get(key)
        if existing is not None and not existing['imported']:
            continue  # partially-imported torrent — already triaged normally
        g = groups.setdefault(key, {
            'hash':          f.get('hash') or '',
            'instance_id':   f.get('instance_id'),
            'files':         [],
            'total_size':    0,
            'trackers':      set(),
            'imported':      True,
            'stored_health': 'unregistered',   # the dead_seeds filter above
            'stored_msg':    f.get('tracker_msg') or '',
        })
        g['files'].append(f)
        g['total_size'] += f['size']
        g['trackers'].update(t for t in (f.get('trackers') or []) if t != 'None')

    # Dead registrations: torrents the tracker dropped whose payload is still
    # alive — on a working cross-seed sibling and/or the hardlinked library copy.
    # The audit merge keeps the healthy claimant per inode and stashes the dead
    # ones in `dead_siblings`; they are invisible everywhere else. Surface each
    # as its own removable registration. Collected before the cap so one cap
    # covers both kinds of row (T8), and against every listed hash rather than
    # only those the cap keeps — a torrent the cap cut is still not also a dead
    # registration, which is how `count_triage_items` counts.
    listed = {k for k, g in groups.items() if g['hash']}
    dead_reg = {}
    for f in torrent_files:
        if f.get('excluded') or not f.get('dead_siblings'):
            continue
        for s in f['dead_siblings']:
            h = s.get('hash')
            if not h:
                continue
            key = sources.registration_key(s.get('instance_id'), h)
            if key in listed:
                continue
            g = dead_reg.setdefault(key, {
                'hash': h, 'instance_id': s.get('instance_id'),
                'files': [], 'total_size': 0, 'trackers': set(),
                'stored_msg': s.get('tracker_msg') or '',
                'alive_library': False, 'alive_sibling': False,
            })
            g['files'].append(f)
            g['total_size'] += f['size']
            g['trackers'].update(t for t in (f.get('trackers') or []) if t != 'None')
            if f.get('imported'):
                g['alive_library'] = True
            if f.get('tracker_health') == 'working':
                g['alive_sibling'] = True

    # T8 — one cap, on the combined list, largest first. It used to be applied to
    # the torrent rows and again to the dead registrations, so a page could hold
    # twice the cap while `truncated` reflected only the first, and the banner
    # said "500" whatever the cap was. The badge (`count_triage_items`) still
    # counts everything.
    listing = sorted([('torrent', g) for g in groups.values()] +
                     [('dead_registration', g) for g in dead_reg.values()],
                     key=lambda kind_group: -kind_group[1]['total_size'])
    total = len(listing)
    listing = listing[:_TRIAGE_GROUP_CAP]

    # S11 — each fetch hands back its rows and its errors from **one** snapshot.
    # This used to call the fetch and then its errors accessor, which reads
    # whichever fetch landed last: under eight gthreads another request's refresh
    # could land in between, leaving this request `[]` rows and no errors, and
    # the gate below reading that silence as a healthy arr.
    #
    # An arr that did not answer contributes no rows, which is the same empty
    # list as an arr that manages nothing — and Triage turns that silence into a
    # verdict with a delete button under it. `arr_configured` is derived from
    # the config rather than from the fetch, so it stays true and the existing
    # banner never fires.
    arr_errors = []
    try:
        media_index, index_errors = fetch_arr_media_index_result(cfg)
        arr_errors.extend(index_errors)
    except Exception as e:
        log.warning("Triage: media index fetch failed: %s", e)
        media_index = []
        # The per-connection loop inside has its own try, so reaching here means
        # the whole call failed and no snapshot was published. Synthesize.
        arr_errors.append({'connection_id': '', 'name': 'Sonarr/Radarr library',
                           'service': '', 'partial': False, 'message': str(e)})
    try:
        all_titles, title_errors = fetch_arr_all_titles_result(cfg)
        arr_errors.extend(title_errors)
    except Exception as e:
        log.warning("Triage: title list fetch failed: %s", e)
        all_titles = []
        arr_errors.append({'connection_id': '', 'name': 'Sonarr/Radarr titles',
                           'service': '', 'partial': False, 'message': str(e)})
    arr_degraded = bool(arr_errors)

    # Index arr titles under every match variant (apostrophes spaced/dropped)
    lib_by_title = {}
    for m in media_index:
        for key in title_match_keys(m.get('title') or ''):
            lib_by_title.setdefault(key, []).append(m)
    titles_by_norm = {}
    for t in all_titles:
        for key in title_match_keys(t.get('title') or ''):
            titles_by_norm.setdefault(key, []).append(t)

    # Non-English content is released under its original-language name while the
    # arr stores the English one, so matching on the release title alone answers
    # "no arr has ever heard of this" for a series the arr is actively managing.
    # The arrs' own `alternateTitles` carry the mapping — and they must, because
    # it is how the arr matched the grab in the first place. Built once per
    # request from `all_titles` (one row per series/movie, already cached), so
    # the per-file media index pays no memory for it.
    title_aliases = title_alias_keys(all_titles)

    conn_by_id = {c['id']: c for c in normalize_arr_connections(cfg)}

    def _arr_url(entry):
        conn = conn_by_id.get(entry.get('connection_id'))
        if not conn:
            return ''
        prefix = '/movie/' if entry.get('service') == 'radarr' else '/series/'
        slug = entry.get('title_slug') or ''
        return link_base(conn) + prefix + (slug or str(entry.get('arr_id') or ''))

    def _conn_name(row):
        return (row.get('connection_name')
                or (conn_by_id.get(row.get('connection_id')) or {}).get('name') or '')

    def _classify(path):
        """One file's library match and its verdict when the tracker has not dropped it.

        Library rows with files are gated to the service that fits the content
        type. A *gate*, not a tiebreak: this used to end `... or lib_rows`, which
        fell back to the wrong-type rows whenever the right type had none, so a
        TV episode of a same-titled series absent from Sonarr matched the film in
        Radarr (Fargo, Hannibal, Westworld, Shōgun — the collisions are not exotic).
        That produced quality_cmp 'same', which is exactly what renders the Force
        import button, and force_import_files then posts replaceExistingFiles
        against the movie's id: one episode deliberately written over a library
        film, past every rejection spec (T1).

        Within the gate the rows are **ranked** (T2, `rank_arr_candidates`) —
        they are pooled across every connection under one title key, so `[0]`
        was whichever instance answered first — and the title list gets the
        same gate, which it never had. The year gate is the shared `arr_year_ok`
        (Radarr ±1, Sonarr one-sided), replacing an endpoint-local copy that was
        Radarr ±1 and blind to a title that is itself a year. Ranking happens
        within the rows a title match produced, aliases included; it never opens
        a second matching path.
        """
        parsed = parse_release_info_for_path(path)
        # Canonical keys first, then the arrs' alternate titles — an exact match
        # always wins, an alias only rescues what would otherwise match nothing.
        keys = with_title_aliases(title_match_keys(parsed['title']), title_aliases)
        is_episode = parsed['season'] is not None
        preferred = 'sonarr' if is_episode else 'radarr'
        # Gated per key, as `title_rows` below is: a key holding only the wrong
        # service's rows (a film under the release's own title) must not end the
        # search before an alias reaches the series (T17).
        lib_rows = next((ranked for ranked in
                         (rank_arr_candidates(lib_by_title.get(k, []), parsed, service=preferred)
                          for k in keys)
                         if ranked), [])
        if is_episode:
            # Same episode, or any episode of the same season for season packs
            se_tag = (f"s{parsed['season']:02d}e{parsed['episode']:02d}" if parsed['episode'] is not None
                      else f"s{parsed['season']:02d}e")
            matches = [r for r in lib_rows
                       if se_tag in os.path.basename(r.get('relative_path') or r.get('path') or '').lower()]
        else:
            matches = lib_rows
        library_match, library_rivals = _triage_pick_instance(matches, parsed)
        title_rows = next((ranked for ranked in
                           (rank_arr_candidates(titles_by_norm.get(k, []), parsed, service=preferred)
                            for k in keys)
                           if ranked), [])
        title_hit, title_rivals = _triage_pick_instance(title_rows, parsed)

        if library_match:
            verdict = 'superseded'
        elif title_hit or lib_rows:
            verdict = 'import_pending'
        elif arr_degraded:
            # `not_in_library` means "no arr has ever heard of this", and its
            # copy ends "junk can be deleted" — a not-imported torrent has no
            # hardlink anywhere by definition, so those files are the only copy.
            # That verdict must not be reachable when no arr answered: absence
            # of evidence is not evidence of absence (the same rule Phase 2's
            # source guard applies to the torrent client). `superseded` and
            # `import_pending` are positive matches and stand on their own; only
            # the verdict derived purely from silence is suppressed.
            verdict = 'library_unknown'
        else:
            verdict = 'not_in_library'
        return {'parsed': parsed, 'verdict': verdict,
                'match': library_match, 'match_rivals': library_rivals,
                'title': title_hit, 'title_rivals': title_rivals}

    def _library_payload(c):
        parsed = c['parsed']
        if c['match']:
            row, rivals = c['match'], c['match_rivals']
            quality = row.get('file_quality_name') or ''
            payload = {
                'title':        row.get('title') or '',
                'year':         row.get('year'),
                'service':      row.get('service') or '',
                'quality_name': quality,
                'hdr':          row.get('file_hdr') or '',
                'filename':     os.path.basename(row.get('path') or ''),
                'arr_url':      _arr_url(row),
                'quality_cmp':  compare_release_quality(parsed, quality),
                # Addressing for force-import: the arr already holds a file for
                # this title, so replacing it needs the item's own id, not a path.
                'arr_id':        row.get('arr_id'),
                'connection_id': row.get('connection_id'),
            }
        elif c['title']:
            row, rivals = c['title'], c['title_rivals']
            payload = {
                'title':        row.get('title') or '',
                'year':         row.get('year'),
                'service':      row.get('service') or '',
                'quality_name': '',
                'hdr':          '',
                'filename':     '',
                'arr_url':      _arr_url(row),
                'quality_cmp':  'unknown',
                'arr_id':        row.get('arr_id'),
                'connection_id': row.get('connection_id'),
            }
        else:
            return None
        # T2 — the instance a rescan and a force import go to, and every other
        # instance that also holds the title. Two instances holding one title is
        # a legitimate configuration (1080p + 4K), and "your library already has
        # this" is true of both, so the row says so rather than picking silently.
        payload['connection_name'] = _conn_name(row)
        payload['others'] = [{
            'connection_id': r.get('connection_id'),
            'name':          _conn_name(r),
            'quality_name':  r.get('file_quality_name') or '',
            'quality_cmp':   (compare_release_quality(parsed, r['file_quality_name'])
                              if r.get('file_quality_name') else 'unknown'),
        } for r in rivals]
        return payload

    def _dead_registration_item(g):
        videos = [f for f in g['files']
                  if os.path.splitext(f['path'])[1].lower() in _VIDEO_EXTS]
        rep = max(videos or g['files'], key=lambda f: f['size'])
        parsed = parse_release_info_for_path(rep['path'])
        covered = [parse_release_info_for_path(f['path']) for f in videos] or [parsed]
        return {
            'reg':            sources.registration_key(g['instance_id'], g['hash']),
            'hash':           g['hash'],
            'instance_id':    g['instance_id'],
            'rep_path':       rep['path'],
            'paths':          [f['path'] for f in g['files']],
            'file_count':     len(g['files']),
            'total_size':     g['total_size'],
            'trackers':       sorted(g['trackers']),
            'verdict':        'dead_registration',
            # Live re-verify happens client-side: a registration the tracker
            # answers for again has recovered — drop it, exactly like dead_seed.
            'verdict_alternatives': {'working': None,
                                     'unregistered': 'dead_registration',
                                     'other': 'dead_registration'},
            'verdict_spread': None,
            # Deliberately empty, and the UI renders no Exclude action for these
            # rows (T6). These `paths` are the **healthy carrier's** — a file a
            # working cross-seed is seeding right now. Excluding one hides a live
            # file from the walk while the dead registration it was meant to
            # address is still sitting in the client. Exclusion is not a
            # meaningful answer to this row at all; removing the registration is.
            'exclusion_patterns': [],
            'is_duplicate':   False,
            'parsed':         parsed,
            # For the title only: these rows have no library match, so no
            # rescan watch reads it.
            'episodes':       _triage_row_episodes(covered, parsed['season']),
            'library':        None,
            'tracker_health': 'unregistered',
            'tracker_msg':    g['stored_msg'],
            'status':             rep.get('status') or '',
            'completion_unknown': bool(rep.get('completion_unknown')),
            # The files are the carrier's, so neither count describes this
            # registration's own torrent.
            'torrent_files':  None,
            'torrent_size':   None,
            'uploaded':       None,
            'ratio':          None,
            'seeding_time':   None,
            'added_on':       None,
            # The evidence the row's copy asserts — the page renders which (T9).
            'alive_library':  g['alive_library'],
            'alive_sibling':  g['alive_sibling'],
        }

    items = []
    for kind, g in listing:
        if kind == 'dead_registration':
            items.append(_dead_registration_item(g))
            continue
        # Largest first, so the representative is the largest video, as it was.
        videos = sorted((f for f in g['files'] if os.path.splitext(f['path'])[1].lower() in _VIDEO_EXTS),
                        key=lambda f: -f['size'])
        rep = videos[0] if videos else max(g['files'], key=lambda f: f['size'])

        # T5 — one verdict per torrent, earned by every video in it rather than
        # by the largest. A season pack is one decision, so rows stay per torrent,
        # but a pack where one episode is superseded and nine are not in the
        # library used to read as superseded-lower — the state that pre-selected
        # a delete of the whole cross-seed group. Every video is judged, the row
        # takes the verdict that deletes least, and a disagreement ships as
        # `verdict_spread`. An imported dead seed's verdict does not depend on the
        # library, so it is judged on its representative as before.
        voters = videos if videos and not g['imported'] else [rep]
        judged = [_classify(f['path']) for f in voters]
        spread = {}
        for c in judged:
            spread[c['verdict']] = spread.get(c['verdict'], 0) + 1
        fallback = min(spread, key=_TRIAGE_LEAST_DESTRUCTIVE.index)
        chosen = next(c for c in judged if c['verdict'] == fallback)
        parsed = chosen['parsed']
        # The episodes this row covers, for the rescan watch (T11) and the row's
        # title. An imported dead seed was judged on its representative alone,
        # but the row still holds every video, so those are parsed here.
        if g['imported'] and len(videos) > 1:
            covered = [parse_release_info_for_path(f['path']) for f in videos]
        else:
            covered = [c['parsed'] for c in judged]
        episodes = _triage_row_episodes(covered, parsed['season'])

        tracker_health = g.get('stored_health') or 'unknown'
        # What this torrent is when the tracker doesn't say 'unregistered' —
        # health is the only live input to classification, so precomputing the
        # verdict under every health outcome lets the client apply the live
        # answer without re-running any of this.
        if g['imported']:
            # 'working' → None: a torrent the tracker answers for again has
            # recovered (re-registered) — the row disappears on live verify.
            alternatives = {'working': None, 'unregistered': 'dead_seed', 'other': 'dead_seed'}
        else:
            alternatives = {'working': fallback, 'unregistered': 'unregistered', 'other': fallback}

        verdict = _triage_verdict_under(alternatives, tracker_health)
        if verdict is None:
            continue

        # A byte-identical copy of this torrent's data already exists on disk
        # (audit duplicate detection) but isn't hardlinked — a lossless Dedupe
        # target. Distinct from a "same quality" alternate, which is separate data.
        is_duplicate = any(f.get('duplicate_paths') for f in g['files'])

        library = _library_payload(chosen)
        if library is not None and chosen['match']:
            _fold_row_quality(library, [(f['path'], c) for f, c in zip(voters, judged) if c['match']])
            if library['service'] == 'radarr':
                # T26 — the videos matched to this movie, by file name, for the
                # force import's plan. A collection's other films match their own
                # movies, and must never be forced over this one.
                movie = (chosen['match'].get('connection_id'), chosen['match'].get('arr_id'))
                library['match_files'] = sorted({
                    posixpath.basename(f['path'].replace('\\', '/')) for f, c in zip(voters, judged)
                    if c['match'] and (c['match'].get('connection_id'), c['match'].get('arr_id')) == movie})

        items.append({
            # The row's registration (S05) — what /triage/verify keys its
            # answers by, and what the removal acts on. The bare hash wherever a
            # torrent is registered once.
            'reg':            sources.registration_key(g['instance_id'], g['hash']),
            'hash':           g['hash'],
            'instance_id':    g['instance_id'],
            'rep_path':       rep['path'],
            'paths':          [f['path'] for f in g['files']],
            'file_count':     len(g['files']),
            'total_size':     g['total_size'],
            'trackers':       sorted(g['trackers']),
            'verdict':        verdict,
            'verdict_alternatives': alternatives,
            'verdict_spread': spread if len(spread) > 1 else None,
            # Built here, not in the browser — and the safe folder comes off the
            # audit's own stamp, because deciding it needs the whole torrent,
            # every other torrent's paths and the media tree.
            'exclusion_patterns': _triage_exclusion_patterns(
                [f['path'] for f in g['files']], _excl_folder(g['files'])),
            'is_duplicate':   is_duplicate,
            'parsed':         parsed,
            'episodes':       episodes,
            'library':        library,
            'release_group':  _display_group(os.path.basename(rep['path'])),
            'tracker_health': tracker_health,
            'tracker_msg':    g['stored_msg'],
            # What the client is doing, and whether the payload is whole. The
            # item carried neither, so the UI could not have told an in-flight
            # download from junk even if it wanted to (T4). Known-incomplete
            # torrents no longer reach this list at all; `completion_unknown`
            # ones do, and say so rather than vanishing.
            'status':             rep.get('status') or '',
            'completion_unknown': bool(rep.get('completion_unknown')),
            # T5 — what a delete touches is the whole torrent, and this row may
            # list a subset (a partly imported torrent, an excluded file). The
            # file count is the audit's (`_stamp_torrent_files`, sparse); the size
            # arrives from /triage/verify, which has the torrent's own row.
            'torrent_files':  max((f.get('torrent_files') or 0) for f in g['files']) or None,
            'torrent_size':   None,
            # Live-only fields — filled in by /triage/verify
            'uploaded':       None,
            'ratio':          None,
            'seeding_time':   None,
            'added_on':       None,
        })

    _mark_season_packs(items)

    verdict_order = {'dead_seed': 0, 'dead_registration': 1, 'unregistered': 2,
                     'superseded': 3, 'import_pending': 4, 'library_unknown': 5,
                     'not_in_library': 6}
    items.sort(key=lambda i: (verdict_order.get(i['verdict'], 9), -i['total_size']))

    suggestions = _triage_exclusion_suggestions(items)

    # `counts` is gone (T9): nothing read it, and the badge and the Rounds card
    # read `details.triage_counts` off the audit. `shown` / `total` replace a
    # banner that hardcoded "500" (T8); `truncated` stays for an older bundle.
    return jsonify({
        "status":         "success",
        "items":          items,
        "shown":          len(listing),
        "total":          total,
        "truncated":      total > len(listing),
        "arr_configured": bool(conn_by_id),
        "arr_errors":     arr_errors,
        "suggestions":    suggestions,
    })


@app.route('/api/workflows/triage/verify', methods=['POST'])
@require_auth
def workflows_triage_verify():
    """Live tracker verification for a batch of triage items (phase 2).

    The Triage page renders instantly from audit-time data, then posts the
    visible hashes here in sequential batches; each response carries live
    tracker health + upload stats which the client folds into the rows via
    their `verdict_alternatives`. Batches are hard-capped so a request
    finishes in seconds — the per-torrent tracker fan-out in sources/ runs
    8-wide (the ceiling that keeps qui and qBittorrent responsive), and
    sequential batches mean live verification never exceeds the concurrency
    the audit itself uses.
    """
    data = request.get_json(silent=True) or {}
    raw  = data.get('items') or []
    if not isinstance(raw, list) or len(raw) > _TRIAGE_VERIFY_BATCH_MAX:
        return jsonify({"status": "error",
                        "message": f"items must be a list of at most "
                                   f"{_TRIAGE_VERIFY_BATCH_MAX} entries"}), 400
    items = [{'hash': i['hash'], 'instance_id': i.get('instance_id')}
             for i in raw if isinstance(i, dict) and i.get('hash')]
    if not items:
        return jsonify({"status": "success", "details": {}})
    cfg = db_load_config()
    try:
        # Keyed by registration (S05): two instances seeding one torrent have
        # two sets of upload figures and two tracker answers, and the page holds
        # a row per registration.
        details = sources.fetch_torrent_details(cfg, items)
    except Exception as e:
        # qBittorrent raises SourceConnectionError when unreachable — surface
        # it so the UI shows an honest "verification failed" state instead of
        # silently treating every torrent as health-unknown.
        log.warning("Triage verify: torrent detail fetch failed: %s", e)
        return jsonify({"status": "error", "message": str(e)}), 502
    return jsonify({"status": "success", "details": details})


@app.route('/api/workflows/triage/queue')
@require_auth
def workflows_triage_queue():
    """TRIAGE T28 — every arr's stuck downloads, read live and classified (`arr_queue`).

    Its own request, asked after the page's first paint as `/triage/verify` is,
    so Triage's GET stays at zero client calls. An arr or a client that didn't
    answer is said in the body (`connections[].ok`, `client.checked`), never
    as an empty queue.
    """
    cfg = db_load_config()
    body = arr_queue.stuck_queue_report(cfg)
    body['client_name'] = 'qui' if cfg.get('TORRENT_SOURCE') == 'qui' else 'qBittorrent'
    return jsonify({'status': 'success', **body})


# Junk auditorr can recognize in Triage and gently offer to exclude. Detection
# keys off each torrent's representative (largest) file. Patterns use the
# case-insensitive exclusion syntaxes (ext:/contains:/bareword segment) so they
# match regardless of how the release cased its names; the `match` substrings
# let the UI drop the affected rows immediately (the real exclusion only takes
# effect on the next audit walk). Subtitles and Extras/Featurettes are
# deliberately NOT suggested — those are often kept on purpose.
#
# A torrent whose video is in the library no longer reaches this list for its
# `.nfo` or sample (`audit._mark_sidecars`, T19), so an `ext:` chip now means a
# torrent with no video at all. They were the common case, and the chip that
# answered them was a global rule that also hid stray files from Cleanup (#26).
_DISC_SEGMENTS = {'bdmv': 'bluray', 'certificate': 'bluray', 'video_ts': 'dvd', 'audio_ts': 'dvd'}
_SAMPLE_RE     = re.compile(r'(?:^|[ .\-_/])sample(?:[ .\-_/]|$)')
_DISC_PATTERNS = {'bluray': ['BDMV', 'CERTIFICATE'], 'dvd': ['VIDEO_TS', 'AUDIO_TS']}
_DISC_MATCH    = {'bluray': ['bdmv', 'certificate'], 'dvd': ['video_ts', 'audio_ts']}


def _classify_triage_junk(rep_path):
    """('disc', 'bluray'|'dvd') | ('sample', None) | ('ext', '.sfv') | (None, None)."""
    norm = str(rep_path or '').replace('\\', '/').lower()
    for seg in norm.split('/'):
        if seg in _DISC_SEGMENTS:
            return ('disc', _DISC_SEGMENTS[seg])
    if _SAMPLE_RE.search(norm):
        return ('sample', None)
    ext = os.path.splitext(norm)[1]
    if ext and ext not in _VIDEO_EXTS:
        return ('ext', ext)
    return (None, None)


def _triage_exclusion_suggestions(items):
    buckets = {}
    for i in items:
        kind, sub = _classify_triage_junk(i['rep_path'])
        if kind == 'ext':
            key = f'ext:{sub}'
            b = buckets.setdefault(key, {
                'id': key, 'label': f'{sub} files',
                'detail': 'torrents with no video, which Sonarr/Radarr can’t import',
                'patterns': [f'ext:{sub.lstrip(".")}'], 'match': [sub], 'count': 0, 'size': 0})
        elif kind == 'sample':
            b = buckets.setdefault('sample', {
                'id': 'sample', 'label': 'sample clips',
                'detail': 'scene sample videos, not the real release',
                'patterns': ['contains:sample'], 'match': ['sample'], 'count': 0, 'size': 0})
        elif kind == 'disc':
            key = f'disc:{sub}'
            b = buckets.setdefault(key, {
                'id': key, 'label': f'{"Blu-ray" if sub == "bluray" else "DVD"} disc folders',
                'detail': 'full-disc rip structure (matches the disc-rip preset)',
                'patterns': _DISC_PATTERNS[sub], 'match': _DISC_MATCH[sub], 'count': 0, 'size': 0})
        else:
            continue
        b['count'] += 1
        b['size']  += i['total_size']
    return sorted(buckets.values(), key=lambda s: -s['count'])


# Pile order on the page: the lossless piles first — the library's, where green
# belongs, then leftover links a torrent still holds the bytes of (C17); the
# irreversible pile next; the one nothing can be done about until a clean scan
# last. CLEANUP Principle 5 — irreversibility outranks yield — decided by the
# user as option (a), 2026-09-13.
_CLEANUP_PILES = ('keeps_copy', 'leftover', 'only_copy', 'unverified')


@app.route('/api/workflows/cleanup')
@require_auth
def workflows_cleanup():
    """Orphaned files, one row per inode, grouped by release folder and split into piles.

    Built entirely from what the audit stamped — **nothing is stat'ed here**
    (C9). The page used to `os.path.getmtime` every orphan on every load, capped
    at 5,000, and above the cap every age silently vanished.

    Each row is an inode (C5): `path` (the first walked), `paths` (every
    torrent-tree path of it — the bytes go only when all of them go), `size`
    once, `state` (`_cleanup_state`) and `mtime` or `None` ("age unavailable" is
    a readout, never a missing chip).

    Each group ships `excl_folder` — the folder a rule may name, stamped by
    `audit._mark_cleanup_folders` — or `None` with `no_folder_rule` saying why:
    `root`, `media_root` (a category dir shared with the library by name),
    `live_torrent` (the folder also holds files a torrent claims — C16),
    `unverified`, or `not_established` (no stamp: a database whose last audit
    predates it). `loose` is kept as `excl_folder is None` for a stale browser
    bundle, which reads only that flag and would otherwise offer a folder rule
    for every group.

    `pile` is the group's most alarming state: any `unverified` file puts it in
    `unverified`, else any `last_copy` in `only_copy`, else `leftover` when every
    row is a leftover link (`torrent_copy`, C17), else `keeps_copy` — a group
    holding several kinds sits in the most alarming pile with per-file states.
    Groups sort by pile, then oldest first; rows oldest first.

    `freeable_size` is an **upper bound**: each last-copy inode counted once.
    What a run actually frees is the script's to report. `excluded_count` counts
    excluded orphan **records** (inodes), not paths. `keeps_copy` counts every
    lossless row, leftovers included; `leftover` counts those alone.
    """
    beside = {}
    records, excluded_count = _cleanup_records(folders_out=beside)

    folders = {}
    for rec in records:
        paths = _cleanup_paths(rec)
        dir_segs = paths[0].split('/')[:-1]
        top = '/'.join(dir_segs[:2]) if dir_segs else '(root)'
        g = folders.get(top)
        if g is None:
            g = folders[top] = {'folder': top, 'files': [], '_stamps': set(), '_refused': set()}
        g['_stamps'].add(str(rec.get('excl_folder') or ''))
        g['_refused'].add(str(rec.get('excl_refused') or ''))
        mtime = rec.get('mtime')
        g['files'].append({
            'path':  paths[0],
            'paths': paths,
            'size':  rec.get('size') or 0,
            'state': _cleanup_state(rec),
            'mtime': mtime if isinstance(mtime, int) and not isinstance(mtime, bool) else None,
        })

    states = {s: {'count': 0, 'size': 0}
              for s in ('library_copy', 'linked_elsewhere', 'torrent_copy', 'last_copy',
                        'unverified')}
    groups = []
    for top, g in folders.items():
        stamps, refused = g.pop('_stamps'), g.pop('_refused')
        # Every record of a group carries the same stamp; disagreement means some
        # predate it, which is "not established", never "safe".
        if top == '(root)':
            excl, why = None, 'root'
        elif stamps == {top}:
            excl, why = top, None
        elif len(refused) == 1 and '' not in refused:
            excl, why = None, next(iter(refused))
        else:
            excl, why = None, 'not_established'
        present = {f['state'] for f in g['files']}
        pile = ('unverified' if 'unverified' in present
                else 'only_copy' if 'last_copy' in present
                else 'leftover' if present == {'torrent_copy'} else 'keeps_copy')
        for f in g['files']:
            states[f['state']]['count'] += 1
            states[f['state']]['size'] += f['size']
        g['files'].sort(key=lambda f: (f['mtime'] is None, f['mtime'] or 0, f['path']))
        ages = [f['mtime'] for f in g['files'] if f['mtime'] is not None]
        g.update({
            'excl_folder':    excl,
            'no_folder_rule': why,
            'loose':          excl is None,
            'pile':           pile,
            'oldest_mtime':   min(ages) if ages else None,
            'total_size':     sum(f['size'] for f in g['files']),
            'freeable_size':  sum(f['size'] for f in g['files'] if f['state'] == 'last_copy'),
        })
        groups.append(g)
    groups.sort(key=lambda g: (_CLEANUP_PILES.index(g['pile']), g['oldest_mtime'] is None,
                               g['oldest_mtime'] or 0, g['folder']))

    lossless = ('library_copy', 'linked_elsewhere', 'torrent_copy')
    keeps = {'count': sum(states[s]['count'] for s in lossless),
             'size':  sum(states[s]['size'] for s in lossless)}
    return jsonify({
        "status":         "success",
        "groups":         groups,
        "file_count":     len(records),
        "path_count":     sum(len(f['paths']) for g in groups for f in g['files']),
        "total_size":     sum(g['total_size'] for g in groups),
        "freeable_size":  sum(g['freeable_size'] for g in groups),
        "keeps_copy":     keeps,
        "leftover":       states['torrent_copy'],
        "only_copy":      states['last_copy'],
        "unverified":     states['unverified'],
        "states":         states,
        "excluded_count": excluded_count,
        # Torrent folders whose file list didn't load on the last scan: claimed
        # whole, so a stray file in one can't be listed above (C26).
        "unchecked_folders": beside.get('unchecked') or {'count': 0, 'folders': []},
        # Folders with nothing in them at any depth (C27). Not in `file_count`,
        # the badge, the score or Rounds: they free nothing and lose nothing.
        "empty_folders": beside.get('empty') or {'count': 0, 'unknown': False, 'folders': []},
    })


@app.route('/api/workflows/dedupe')
@require_auth
def workflows_dedupe():
    """Duplicate groups, built by the same function the dedupe script is (F13).

    Each group is a set of identical files — one member per inode, every known
    path listed — with a `status` (`linkable` / `cross_device` /
    `unverifiable` / `stale`), a `cause` and a `frees_up_to` maximum. No copy is
    canonical: the script chooses the one to keep, per disk, when it runs. See
    `scripts.build_dedupe_report`.
    """
    cfg = db_load_config()
    report = build_dedupe_report(*_dedupe_records(), cfg)
    return jsonify({"status": "success", **report})


def _dedupe_records():
    """`(torrent records, media records)` for the Dedupe builder — the compact row,
    or both full lists where the last scan predates it.

    The audit persists a compact `dedupe` row (`scripts.dedupe_row`: excluded
    records and records with duplicate partners, keyed by tree), so neither the
    page nor the script deserializes the whole library to keep a sliver of it —
    R6, and C10's shape for Cleanup. The builder's first step is that same
    filter, so the two sources build the same report. A database whose last
    scan predates the row falls back to the full lists until the next scan.

    Pinned (S04): a group is a join of the two trees, so the fallback's two
    reads come from one generation, and the row is one read of one.
    """
    with db_read_snapshot() as snap:
        if db_has_file_results('dedupe', conn=snap):
            row = db_load_file_results('dedupe', conn=snap)
            if isinstance(row, dict):
                return row.get('torrents') or [], row.get('media') or []
        return (db_load_file_results('torrents', conn=snap),
                db_load_file_results('media', conn=snap))


@app.route('/api/workflows/acquire_candidates')
@require_auth
def workflows_acquire_candidates():
    """Backfill's candidates exactly as they will be searched, plus the file counts.

    Grouped and scoped by `_resolve_backfill` — the same call `generate` searches
    from — and by nothing else. This used to ship a row for every unseeded file,
    resolved or not, so the browser could discard the unresolved ones and regroup
    the rest with its own copy of the season key (B7). After B1 that copy could
    not be kept correct at all: whether a season is one pack or N episodes turns
    on how many files the arr holds in it, which the client never sees (B7b).

    Two units, and the page keeps them as two sentences: `counts` is candidates
    (groups — a season pack is one), `resolved_count` / `unresolved_count` are
    files.
    """
    cfg = db_load_config()
    backfill = _resolve_backfill(cfg)
    # The errors of the very fetch the candidates were built from (S11). An
    # instance whose index failed contributes no rows — indistinguishable from
    # one managing nothing — so it is reported rather than left to be inferred
    # from a gap.
    arr_errors = backfill['arr_errors']
    groups = backfill['groups']
    by_scope = {'season': 0, 'episode': 0, 'movie': 0}
    for g in groups:
        by_scope[g['scope']] += 1
    return jsonify({
        "status": "success",
        "candidates": groups,
        "counts": {'candidates': len(groups), **by_scope},
        "resolved_count": backfill['resolved_count'],
        "unresolved_count": backfill['unresolved_count'],
        # B9: how many of the unresolved files are video. The rest are sidecars
        # no arr indexes; these are the ones worth acting on.
        "unresolved_video_count": backfill['unresolved_video_count'],
        # B9's optional half: one unmatched video beside the arr's own path for
        # a file of the same name, or None. Local UI only — never logged.
        "unmatched_example": backfill['unmatched_example'],
        "arr_errors": arr_errors,
    })


_release_jobs = {}   # job_key -> {status, releases, message, ts}
_RELEASE_JOB_TTL = 600  # 10 minutes

def _release_job_key(service, connection_id, arr_id, episode_id, season_number, file_path):
    parts = (service, connection_id, str(arr_id), str(episode_id), str(season_number), file_path or '')
    return ':'.join(parts)

_RES_LABEL_MAP = {'2160p': 2160, '1080p': 1080, '720p': 720, '480p': 480}


def _release_res_label(r):
    """The resolution chip a release belongs to, or `''`.

    The arr's integer decides, as it always has for 2160p/1080p/720p. The SD chip
    (`480p`, BACKFILL B2's note, Phase 14) also takes 576 — `Bluray-576p` is SD —
    and reads the quality name where the integer is 0, because **Radarr's `DVD`
    quality carries resolution 0** (`Quality.cs`: `new Quality(2, "DVD",
    QualitySource.DVD, 0)`, where Sonarr's is 480). `_effective_res_rank`
    already ranks a DVD source as 480p-class, which is how a DVD release was
    rankable and yet unselectable.
    """
    res = r.get('resolution') or 0
    for label, px in _RES_LABEL_MAP.items():
        if res == px:
            return label
    if 0 < res <= 576:
        return '480p'
    if not res:
        q_res, q_src = parse_quality_name(r.get('quality_name'))
        if q_res == '480p' or (not q_res and q_src == 'dvd'):
            return '480p'
    return ''


def _apply_release_filters(rows, download_from, seeding_on, res_filter=None, source_filter=None, hdr_filter=None):
    groups = {}
    for r in rows:
        key = (r['title'].lower().strip(), r['size'])
        groups.setdefault(key, []).append(r)
    if seeding_on:
        groups = {k: v for k, v in groups.items() if any(r['indexer'] in seeding_on for r in v)}
    filtered = []
    for v in groups.values():
        for r in v:
            if download_from and r['indexer'] not in download_from:
                continue
            filtered.append(r)
    if res_filter:
        target_labels = {r for r in res_filter if r in _RES_LABEL_MAP}
        if target_labels:
            filtered = [r for r in filtered if _release_res_label(r) in target_labels]
    if source_filter:
        # Match on the *quality name*, never the raw `source` field. That field
        # is a serialized C# enum and the two services do not spell it the same
        # way: Sonarr says 'web' where Radarr says 'webdl', 'webRip' where
        # Radarr says 'webrip', and HDTV is 'television' on Sonarr against 'tv'
        # on Radarr — so the HDTV chip matched nothing on either service and
        # WEB-DL/WEBRip matched nothing on any Sonarr candidate. The failure was
        # silent: the candidate came back `not_found`, indistinguishable from
        # "no release exists". `parse_quality_name` maps the display string both
        # services do agree on ('WEBDL-1080p', 'HDTV-720p', 'Bluray-1080p
        # Remux') onto the chips' own vocabulary, and it is what the rest of
        # auditorr already uses — this was the last consumer of the raw enum.
        # It also subsumes the old Remux special case, since 'remux' is matched
        # ahead of 'bluray' in _SOURCE_NAME_PATTERNS.
        def _source_match(r):
            _, src = parse_quality_name(r.get('quality_name'))
            return src in source_filter
        filtered = [r for r in filtered if _source_match(r)]
    if hdr_filter:
        # 'SDR' maps to empty string (no HDR detected); other values match hdr field directly
        target_hdr = {'' if h == 'SDR' else h for h in hdr_filter}
        filtered = [r for r in filtered if r.get('hdr', '') in target_hdr]
    # Sort: custom format score desc, quality weight desc, seeders desc (matches
    # Sonarr/Radarr interactive search order). `or 0`, not a .get default: both
    # arrs declare Seeders as `int?`, so the key is present and null where an
    # indexer reports none. (It was null on every Usenet row too, before
    # `fetch_release_matrix` stopped letting them through — B14.)
    filtered.sort(key=lambda r: (r.get('custom_format_score') or 0, r.get('quality_weight') or 0,
                                 r.get('seeders') or 0), reverse=True)
    return filtered


# Within this fraction of the local size a release still counts as "the same
# payload". A scene torrent carries an .nfo, an .srr and often a sample beside
# the video, so byte equality with the one library file is the rarer case.
_SIZE_MATCH_TOLERANCE = 0.01


def _release_closeness(release, local):
    """`(sort_key, size_delta, match)` — how close a release is to the file on disk.

    `match` is the per-field breakdown the page renders beside each release, in
    Trumped's vocabulary: `same` / `partial` / `diff`, or `''` where there is no
    evidence either way (an unparseable quality, SDR on both sides).
    """
    want = local.get('total_size') or 0
    size = release.get('size') or 0
    delta = size - want if (want and size) else None
    if delta is None:
        size_match, size_tier = '', 2
    elif delta == 0:
        size_match, size_tier = 'same', 0
    elif abs(delta) <= want * _SIZE_MATCH_TOLERANCE:
        size_match, size_tier = 'partial', 1
    else:
        size_match, size_tier = 'diff', 2

    l_res, l_src = parse_quality_name(local.get('file_quality'))
    r_res, r_src = parse_quality_name(release.get('quality_name'))
    if not (l_res or l_src) or not (r_res or r_src):
        quality_match, quality_tier = '', 2
    elif (l_res, l_src) == (r_res, r_src):
        quality_match, quality_tier = 'same', 0
    elif (l_res and l_res == r_res) or (l_src and l_src == r_src):
        quality_match, quality_tier = 'partial', 1
    else:
        quality_match, quality_tier = 'diff', 2

    l_hdr, r_hdr = local.get('file_hdr') or '', release.get('hdr') or ''
    hdr_match = '' if not (l_hdr or r_hdr) else ('same' if l_hdr == r_hdr else 'diff')
    hdr_tier = 0 if l_hdr == r_hdr else 1

    key = (size_tier, quality_tier, hdr_tier, -(release.get('seeders') or 0),
           abs(delta) if delta is not None else float('inf'))
    return key, delta, {'size': size_match, 'quality': quality_match, 'hdr': hdr_match}


def _rank_releases(rows, rank='upgrade', local=None):
    """Order one candidate's filtered releases, and attach the evidence (B3).

    `upgrade` (the default, amendment 2) keeps the arr's own interactive-search
    order — custom format score, quality weight, seeders — which answers *"what
    is the best copy of this?"*. `closest` answers the other question, *"which
    of these is the file I already have?"*: exact size, then within
    `_SIZE_MATCH_TOLERANCE`, then quality, then HDR, then seeders. That is the
    release the file on disk came from, so grabbing it leaves the library where
    it started with a seed behind it — the conservative choice, and the one to
    pick when a backfill must not change what the library holds.

    **Both orders attach the same evidence** (`size_delta`, `match`), because the
    closeness of a release to the file you already have is worth showing whether
    or not it decides the order.

    Rows are expected in upgrade order already (`_apply_release_filters`) and the
    sort is stable, so ties keep it.

    Without a `local` file there is nothing to be close to and rows come back
    as given.
    """
    if not local:
        return rows
    scored = []
    for r in rows:
        key, delta, match = _release_closeness(r, local)
        scored.append((key, dict(r, size_delta=delta, match=match)))
    if rank != 'upgrade':
        scored.sort(key=lambda kr: kr[0])
    return [r for _key, r in scored]


def _sweep_backfill_jobs():
    """Expire Backfill's in-memory jobs: release searches and finished generate runs.

    Called from `watch_import/active` — which every open auditorr page polls every
    five seconds — as well as from the endpoints that own the jobs. Release
    searches used to be swept only from inside `acquire_releases`, so an entry
    lived until the next release search, which may never come (B13).
    """
    now = time.time()
    for k in [k for k, v in list(_release_jobs.items()) if now - v['ts'] > _RELEASE_JOB_TTL]:
        _release_jobs.pop(k, None)
    with _gen_jobs_lock:
        _sweep_gen_jobs(now)


def _csv_arg(name):
    return [v for v in (request.args.get(name) or '').split(',') if v]


@app.route('/api/workflows/acquire_releases')
@require_auth
def workflows_acquire_releases():
    service = request.args.get('service', '')
    connection_id = request.args.get('connection_id', '')
    arr_id = request.args.get('arr_id', type=int)
    episode_id = request.args.get('episode_id', type=int)
    season_number = request.args.get('season_number', type=int)
    file_path = request.args.get('path', '') or None
    if not service or not connection_id or arr_id is None:
        return jsonify({"status": "error", "message": "service, connection_id, and arr_id are required"}), 400

    _sweep_backfill_jobs()

    job_key = _release_job_key(service, connection_id, arr_id, episode_id, season_number, file_path)

    if job_key in _release_jobs:
        job = _release_jobs[job_key]
        if job['status'] == 'done':
            cfg = db_load_config()
            # The same filters `generate` applies, on this branch too (B13). It
            # applied the indexer strategy and dropped resolution/source/HDR, so
            # one endpoint answered the same inputs two ways depending on whether
            # the search happened to be cached.
            releases = _apply_release_filters(
                job['releases'],
                cfg.get('ACQUIRE_DOWNLOAD_FROM') or [],
                cfg.get('ACQUIRE_SEEDING_ON') or [],
                res_filter=_csv_arg('res_filter'),
                source_filter=_csv_arg('source_filter'),
                hdr_filter=_csv_arg('hdr_filter'),
            )
            return jsonify({"status": "done", "releases": releases})
        return jsonify({"status": job['status'], "message": job.get('message', '')})

    # Start a new background search
    cfg = db_load_config()
    _release_jobs[job_key] = {'status': 'searching', 'releases': None, 'ts': time.time()}

    def do_search():
        try:
            rows = fetch_release_matrix(
                cfg, service, connection_id, arr_id,
                episode_id=episode_id, season_number=season_number, file_path=file_path,
            )
            _release_jobs[job_key] = {'status': 'done', 'releases': rows, 'ts': time.time()}
        except Exception as e:
            log.warning("Release search failed for %s: %s", job_key, e)
            _release_jobs[job_key] = {'status': 'error', 'message': str(e), 'releases': None, 'ts': time.time()}

    threading.Thread(target=do_search, daemon=True).start()
    return jsonify({'status': 'searching'})


@app.route('/api/workflows/grab_release', methods=['POST'])
@require_auth
def workflows_grab_release():
    data = request.json or {}
    service      = data.get('service', '')
    connection_id = data.get('connection_id', '')
    guid         = data.get('guid', '')
    indexer_id   = data.get('indexer_id')
    if not service or not connection_id or not guid or indexer_id is None:
        return jsonify({"status": "error", "message": "service, connection_id, guid, and indexer_id are required"}), 400
    cfg = db_load_config()

    # B12 — a candidate whose download is already in the arr's queue is not
    # grabbed again: not by a retry after a timeout the arr had in fact
    # processed, not by a second run, not by a click on a row that reported
    # failure. `force` is the page's "Grab anyway". Advisory: a queue that cannot
    # be read does not block the grab — the cost there is a possible duplicate
    # download, not a lost file — and the answer says it was not checked.
    queue_checked = None
    arr_id = data.get('arr_id')
    if isinstance(arr_id, int) and not data.get('force'):
        season = data.get('season_number')
        queued = queue_records_for_item(
            cfg, service, connection_id, arr_id,
            episode_ids=_int_list(data.get('episode_ids')) or None,
            season_number=season if isinstance(season, int) else None)
        queue_checked = queued is not None
        if queued:
            titles = [q.get('title') for q in queued if q.get('title')]
            name = 'Sonarr' if service == 'sonarr' else 'Radarr'
            return jsonify({"status": "error", "code": "already_queued", "titles": titles[:5],
                            "message": f"Already in {name}'s queue: {titles[0] if titles else 'this item'}"}), 409
    try:
        grab_release(cfg, service, connection_id, guid, indexer_id)
        return jsonify({"status": "success", "queue_checked": queue_checked})
    except Exception as e:
        return _grab_failure(e, service, guid)


def _grab_failure(e, service, guid):
    """The answer to a `grab_release` that raised: the arr's own words, as a 400.

    Shared by Backfill's grab and the season-pack grab (T25), so both say the
    same thing about the same failure.
    """
    if not isinstance(e, urllib.error.HTTPError):
        log.warning("Grab failed for %s/%s: %s", service, guid, e)
        return jsonify({"status": "error", "message": str(e)}), 400
    body = e.read().decode(errors='replace')
    msg = f"HTTP {e.code}: {e.reason}"
    parsed = False
    try:
        msg = json.loads(body).get('message') or msg
        parsed = True
    except Exception:
        pass
    log.warning("Grab failed for %s/%s: %s", service, guid, msg)
    out = {"status": "error", "message": msg}
    # The one failure a fresh search fixes: the guid fell out of the arr's
    # release cache, which both arrs answer with a 404 and this message.
    # Anything else — an indexer error, an auth failure, a timeout on a grab
    # the arr may already have processed — is surfaced as it is and never
    # retried automatically, because the retry grabs a second copy (B12).
    if 'requested release in cache' in msg.lower() or (e.code == 404 and not parsed):
        out['code'] = 'stale_release'
    return jsonify(out), 400


# ---------------------------------------------------------------------------
# Prune (PRUNE, prompts/active/PRUNE.md): the page's facts, built by a job
# ---------------------------------------------------------------------------
#
# Opening the page asks Plex (its library and every play), the arrs (titles and
# tags) and the client (every registration, live): tens of seconds on a large
# library. So a GET starts one job and answers its progress, and the page polls
# until the answer is in. The answer is kept for `_PRUNE_CACHE_SECS`, and for
# as long as the scan, the Plex setup and the viewers it was built from stay
# the same: a scan's `audit_complete` reloads the page and builds it again.
# There's no refresh button, by the app's rule.

_prune_job = {'job': None}
_prune_lock = threading.Lock()
_PRUNE_CACHE_SECS = 600
_PRUNE_CONFIG_KEYS = ('MEDIA_PATH', 'PLEX_URL', 'PLEX_PATH', 'PLEX_LOCAL_PATH', 'TAUTULLI_URL',
                      'PRUNE_WATCH_USERS', 'PRUNE_KEEP_LABEL', 'PRUNE_KEEP_TAG', 'TORRENT_SOURCE')


def _prune_cache_key(cfg):
    gen = db_get_meta('audit_generation') or {}
    secrets_set = [bool(cfg.get('PLEX_TOKEN')), bool(cfg.get('TAUTULLI_API_KEY'))]
    return json.dumps([gen.get('id'), secrets_set] + [cfg.get(k) for k in _PRUNE_CONFIG_KEYS],
                      sort_keys=True, default=str)


def _prune_build(cfg, phase, ctx=None):
    """The page's answer (see `prune.join_watch`, `prune.torrent_facts`).

    `ctx`, a dict, is filled with what a delete's check reads beside it (P20):
    the scan's units and groups with their registration keys, what Plex calls
    each unit, and when the plays were read. None of it goes to the page."""
    import prune
    import watch
    from arr import fetch_arr_tag_labels
    base = {'status': 'success', 'enabled': prune.prune_enabled(cfg)}
    if not base['enabled']:
        return base
    phase('scan')
    row = db_load_file_results('prune')
    if not isinstance(row, dict) or not row.get('version') or not row.get('enabled'):
        # Before the first scan with Plex set up: the scan builds the row only then.
        return {**base, 'unavailable': 'no_scan'}
    if row.get('unavailable'):
        return {**base, 'unavailable': row['unavailable']}
    gen = db_get_meta('audit_generation') or {}
    facts_at = int(time.time())

    phase('arr')
    titles, title_errors = fetch_arr_all_titles_result(cfg)
    tag_labels = fetch_arr_tag_labels(cfg) if str(cfg.get('PRUNE_KEEP_TAG') or '').strip() else {}

    watch_out = {'source': watch.history_source(cfg), 'ok': False}
    per = None
    try:
        phase('plex')
        lib = watch.library(cfg, progress=lambda d, t: phase('plex', d, t),
                            folders_progress=lambda d, t: phase('folders', d, t))
        phase('plays')
        got = watch.plays(cfg, progress=lambda d, t: phase('plays', d, t),
                          plex_progress=lambda d, t: phase('plays_plex', d, t))
        plays = got['plays']
        _allowed, ignored = watch.viewer_filter(cfg)
        per, counts = prune.join_watch(cfg, row, titles, tag_labels, lib, plays,
                                       lambda p: watch.local_path(cfg, p))
        first = min((p['at'] for p in plays), default=None)
        # `source` is whose accounts the picks are; `sources` whose plays these are.
        watch_out = {'source': watch.history_source(cfg), 'sources': got['sources'], 'ok': True,
                     'viewers': got['viewers'], 'picks_ignored': ignored,
                     'plex_only': got['plex_only'], 'plex_unmatched': got['plex_unmatched'],
                     'first_play': first // 86400 if first is not None else None,
                     'movies': len(lib['movies']), 'shows': len(lib['shows']), **counts}
    except watch.WatchError as e:
        watch_out['message'] = str(e)
    except Exception as e:
        log.warning("Prune: the watch history could not be read: %s", type(e).__name__)
        watch_out['message'] = f'Unexpected error ({type(e).__name__})'

    phase('client')
    live_rows, torrents_out = None, {'ok': False}
    try:
        rows, report = sources.list_torrents_detailed(cfg)
        failed = (report or {}).get('instances_failed') or []
        if failed:
            torrents_out['message'] = (f'{len(failed)} client instances did not answer' if len(failed) > 1
                                       else 'A client instance did not answer')
        else:
            live_rows, torrents_out = rows, {'ok': True}
    except Exception as e:
        log.warning("Prune: the client could not be listed: %s", type(e).__name__)
        torrents_out['message'] = 'The torrent client could not be listed'
    today = datetime.now().date()
    groups, first_day = prune.torrent_facts(row, live_rows, db_load_upload_points(), today,
                                            baseline=db_load_upload_baseline())
    trackers = sorted({r['tracker'] for g in groups for r in g['regs'] if r.get('tracker')})
    rules = cfg.get('PRUNE_TRACKER_RULES') or {}
    units = prune.unit_rows(row, titles, per)
    if ctx is not None and per is not None:
        try:
            began = datetime.fromisoformat(str(gen.get('started') or gen.get('id'))).timestamp()
        except ValueError:
            began = 0.0
        ctx.update(units=row['units'], groups=row['groups'], facts=units,
                   keys=[u['keys'] for u in per], facts_at=facts_at,
                   new_since=began - _PRUNE_NEW_MARGIN)
    return {
        **base,
        'generated_at': int(time.time()),
        'today':        today.toordinal() - datetime(1970, 1, 1).date().toordinal(),
        'scan_at':      gen.get('id'),
        'arr':          {'ok': not title_errors,
                         'failed': [e.get('name') or e.get('connection_id') for e in title_errors]},
        'watch':        watch_out,
        'torrents':     torrents_out,
        # `estimated`: before `first_day`, each torrent's figure is P14's
        # stand-in (exact where its last activity says, else its lifetime
        # average), so the page never reads a window as "since" that day.
        'uploads':      {'first_day': first_day, 'windows': list(prune.UPLOAD_WINDOWS),
                         'estimated': live_rows is not None},
        'trackers':     trackers,
        'tracker_rules': {t: rules[t] for t in trackers if t in rules},
        'units':        units,
        'groups':       groups,
    }


def _prune_run(job, cfg):
    def phase(name, done=None, total=None):
        job['phase'], job['done'], job['total'] = name, done, total
    try:
        job['result'] = _prune_build(cfg, phase, job['ctx'])
        job['state'] = 'done'
    except Exception as e:
        log.warning("Prune: the page's job failed: %s", type(e).__name__)
        job['state'] = 'error'
        job['message'] = f'Could not build the list ({type(e).__name__})'
    finally:
        job['finished_at'] = time.monotonic()
        malloc_trim()


@app.route('/api/workflows/prune')
@require_auth
def workflows_prune():
    """Prune's facts, or the job building them (`{state: 'running', phase, done, total}`).

    A fresh answer for the same scan and setup is served as it is. Otherwise a
    job is started (one at a time) and the page polls this until it's done.
    """
    cfg = db_load_config()
    key = _prune_cache_key(cfg)
    now = time.monotonic()
    result = None
    with _prune_lock:
        job = _prune_job['job']
        if job is not None and job['state'] == 'running':
            return jsonify({'status': 'success', 'state': 'running', 'phase': job['phase'],
                            'done': job['done'], 'total': job['total']})
        if job is not None and job['key'] == key and job['state'] == 'done' \
                and now - job['finished_at'] < _PRUNE_CACHE_SECS:
            result = job['result']
        elif job is not None and job['key'] == key and job['state'] == 'error' \
                and request.args.get('retry') != '1':
            return jsonify({'status': 'error', 'state': 'error', 'message': job['message']}), 502
        else:
            job = {'key': key, 'state': 'running', 'phase': 'start', 'done': None, 'total': None,
                   'started_at': now, 'finished_at': None, 'result': None, 'message': None, 'ctx': {}}
            _prune_job['job'] = job
    if result is not None:
        # What's ignored or deleted is read now, so either shows at once.
        return jsonify({**result, 'state': 'done', **_prune_page_state(cfg)})
    threading.Thread(target=_prune_run, args=(job, cfg), daemon=True).start()
    return jsonify({'status': 'success', 'state': 'running', 'phase': 'start',
                    'done': None, 'total': None})


# ---------------------------------------------------------------------------
# Prune's ignore list, delete and re-grab (PRUNE P18–P20)
# ---------------------------------------------------------------------------
#
# auditorr still writes nothing under /data: library files go through the arr
# that holds them, torrents and their files through the client. Two steps, each
# an operation on a thread that the page polls, since a season's files can take
# the arr minutes:
#
# * the **plan** reads every side live and changes nothing: each title ready, or
#   refused and why, and what it would free;
# * the **execute** takes a plan, and for each ready title reads it all again,
#   refuses one that's changed, then unmonitors it, has the arr delete its
#   library files, checks the torrents once more and removes them. Library
#   first, so a delete that fails half way leaves the bytes in the torrents.

_prune_ops = {}
_prune_ops_lock = threading.Lock()
_PRUNE_OP_TTL = 3600         # a finished operation stays readable for an hour
_PRUNE_OPS_KEPT = 10
_PRUNE_TITLES_MAX = 50       # titles one delete takes
_PRUNE_FACTS_SECS = 3600     # the list a plan starts from can be this old
_PRUNE_PLAN_SECS = 1800      # and the plan a delete starts from
_PRUNE_LISTING_BOUND = 1500  # torrents one title's ownership check asks for their files
_PRUNE_NEW_MARGIN = 86400    # "added since the scan" allows for the client's clock


class _PruneStop(Exception):
    """Something every title needs didn't answer, so none can be judged."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _prune_client_name(cfg):
    return 'qui' if cfg.get('TORRENT_SOURCE') == 'qui' else 'qBittorrent'


def _prune_op_view(op):
    """An operation as the page sees it, without what only the server needs."""
    out = {k: v for k, v in op.items() if not k.startswith('_') and k != 'titles'}
    out['titles'] = [{k: v for k, v in t.items() if not k.startswith('_')} for t in list(op['titles'])]
    return out


def _prune_new_op(kind, op_id, total, **extra):
    """Callers hold `_prune_ops_lock`. Every key an operation or one of its
    titles ever has is there from the start: a poll reads them while the thread
    writes them, and a key appearing mid-read raises."""
    now = time.time()
    finished = sorted((o for o in _prune_ops.values() if o['finished_at']),
                      key=lambda o: o['finished_at'], reverse=True)
    for i, o in enumerate(finished):
        if i >= _PRUNE_OPS_KEPT or now - o['finished_at'] > _PRUNE_OP_TTL:
            _prune_ops.pop(o['id'], None)
    op = {'id': op_id, 'kind': kind, 'state': 'running', 'done': 0, 'total': total,
          'code': None, 'message': None, 'stopping': False, 'started_at': now,
          'finished_at': None, 'titles': [], **extra}
    _prune_ops[op_id] = op
    return op


def _prune_running(kind):
    """The running operation of a kind, or None. Callers hold `_prune_ops_lock`."""
    return next((o for o in _prune_ops.values() if o['kind'] == kind and o['state'] == 'running'), None)


def _prune_gone_units(records=None):
    """Every unit deleted since the last scan began. The scan's row still lists
    them, so the page leaves them out, and Leaving Soon won't take them, until a
    scan that began later publishes."""
    import prune
    if records is None:
        records = db_get_meta(prune.HISTORY_KEY) or []
    gen = db_get_meta('audit_generation') or {}
    since = gen.get('started') or gen.get('id') or ''
    return [u for r in records if r.get('deleted_at') and r['deleted_at'] >= since
            for u in r.get('units') or []]


def _prune_page_state(cfg):
    """What the page needs beside its facts, read when it asks and never cached:
    what's ignored, what's been deleted, and whether deleting is allowed.

    `gone` is every unit deleted since the last scan began. The scan's row still
    lists them, so the page leaves them out until a scan that began later
    publishes."""
    import prune
    records = db_get_meta(prune.HISTORY_KEY) or []
    with _prune_ops_lock:
        op = _prune_running('execute')
        running = op['id'] if op else None
    return {
        'ignored': db_get_meta(prune.IGNORED_KEY) or [],
        'pruned':  prune.history_rows(records, {running} if running else set()),
        'gone':    _prune_gone_units(records),
        'running': running,
        'client':  _prune_client_name(cfg),
        'can_delete': {'library': bool(cfg.get('ALLOW_LIBRARY_DELETE')),
                       'torrents': bool(cfg.get('ALLOW_CLIENT_DELETE'))},
        'titles_max': _PRUNE_TITLES_MAX,
        'leaving':    db_get_meta(prune.LEAVING_KEY) or None,
    }


@app.route('/api/workflows/prune/ignore', methods=['POST'])
@require_auth
def workflows_prune_ignore():
    """Take titles off Prune's list, or put them back (P18).

    `{add: [{units: [[connection, service, arr id, season]], title, sub}],
    remove: [entry id]}`. Answers the whole list. No scan is nudged: it changes
    what the page shows, not what's counted. A title ignored while it's in
    Leaving Soon is taken out of Plex too (`_prune_leaving_ignored`)."""
    import prune
    data = request.json or {}
    add = [a for a in (data.get('add') or []) if isinstance(a, dict)]
    remove = {str(r) for r in (data.get('remove') or [])}
    if not add and not remove:
        return jsonify({'status': 'error', 'message': 'Nothing to ignore or put back'}), 400
    if any(prune.clean_units(a.get('units')) is None for a in add):
        return jsonify({'status': 'error', 'message': 'That title could not be read'}), 400
    counts = {}

    def change(entries):
        kept = [e for e in entries or [] if e.get('id') not in remove]
        counts['removed'] = len(entries or []) - len(kept)
        out, counts['added'] = prune.add_ignored(
            kept, add, datetime.now().isoformat(timespec='seconds'), lambda: secrets.token_hex(6))
        return out
    entries = db_update_meta(prune.IGNORED_KEY, change)
    log.info("Prune: %d title(s) ignored, %d put back", counts['added'], counts['removed'])
    # Saved first: what Plex says can't undo an ignore. Putting one back adds
    # nothing to Leaving Soon; the next pick or Update decides.
    leaving = _prune_leaving_ignored(entries) if counts['added'] else {}
    return jsonify({'status': 'success', 'ignored': entries, **counts, **leaving})


def _prune_held_titles(cfg, data, posted):
    """The posted titles matched to the list still held for the page, as
    `(ctx, [{units, title, sub, _group}])`, or `(None, response)` when that
    list isn't the one the page was built from (409 `stale`, the page reads it
    again). Shared by the plan and Leaving Soon."""
    import prune
    key = _prune_cache_key(cfg)
    with _prune_lock:
        job = _prune_job['job']
        result = (job or {}).get('result') or {}
        if job is None or job['state'] != 'done' or not job['ctx'] or job['key'] != key \
                or result.get('generated_at') != data.get('generated_at') \
                or time.time() - result['generated_at'] > _PRUNE_FACTS_SECS:
            return None, _prune_stale()
        ctx = {**job['ctx'], 'bins': {}}
    group_of = {tuple(u[:4]): u[10] for u in ctx['units']}
    titles = []
    for t in posted:
        units = prune.clean_units(t.get('units'))
        gi = group_of.get(tuple(units[0])) if units else None
        if gi is None or {tuple(u) for u in units} != {tuple(ctx['units'][i][:4])
                                                      for i in ctx['groups'][gi][0]}:
            return None, _prune_stale()
        if not any(x['_group'] == gi for x in titles):
            titles.append({'key': json.dumps(units[0]), 'units': units, '_group': gi,
                           'title': str(t.get('title') or '')[:300], 'sub': str(t.get('sub') or '')[:300]})
    return ctx, titles


# ── Leaving Soon (P21) ───────────────────────────────────────────────────────
#
# A Plex collection per library holding the page's top candidates, on everyone's
# Home. The page posts the titles in its own order when the user presses Update
# (the ranking is the browser's, P8), and this makes Plex hold exactly those.
# What it changes in Plex is only ever its own collections, by rating key.

_prune_leaving_lock = threading.Lock()
# How long a delete waits for an update in progress before leaving the title
# to the next update.
_PRUNE_LEAVING_WAIT = 60


def _prune_leaving_items(cfg, wanted):
    """Each title's Plex items, found now: `(want, placed)`. `wanted` is
    `[(movie keys, [(show key, season)])]` a title; `want` is `{section: (kind,
    [rating keys])}`, and `placed[i]` title `i`'s `[[section, rating key]]`,
    empty where Plex had nothing for it. It's stored with the title, so a
    delete takes out what the update put in."""
    from watch import _plex
    movies = [k for m, _s in wanted for k in m]
    meta = _plex.items(cfg, movies) if movies else {}
    shows = {}
    for _m, ss in wanted:
        for show, _n in ss:
            if show not in shows:
                shows[show] = {s['index']: s for s in _plex.seasons(cfg, show) if s['section']}
    want, placed = {}, []

    def put(section, kind, key, mine):
        keys = want.setdefault(section, (kind, []))[1]
        if key not in keys:
            keys.append(key)
        mine.append([section, key])
    for m, ss in wanted:
        mine = []
        for k in m:
            it = meta.get(k)
            if it and it['type'] == 'movie' and it['section']:
                put(it['section'], 'movie', k, mine)
        for show, n in ss:
            s = shows.get(show, {}).get(n)
            if s:
                put(s['section'], 'season', s['key'], mine)
        placed.append(mine)
    return want, placed


def _prune_leaving_sync(cfg, want, cols, problems):
    """Make Plex hold `want` (`_prune_leaving_items`'), changing `cols` (the
    collections auditorr made, `{section: {key, kind, items, pinned}}`) as each
    one changes, so a failure part way still knows what it made. Raises
    `PlexError` when Plex stops answering; what's merely cosmetic (the
    description, Home) goes into `problems` instead. Returns `(added, removed)`."""
    import prune
    from watch import _plex
    have = {}
    for section, c in list(cols.items()):
        have[section] = _plex.collection_items(cfg, c['key'])
        if have[section] is None:
            cols.pop(section)
    mid = None
    added = removed = 0
    for act in prune.leaving_changes(want, cols, have):
        if act[0] == 'delete':
            _plex.collection_delete(cfg, act[2])
            removed += len(have.get(act[1]) or ())
            cols.pop(act[1], None)
            continue
        mid = mid or _plex.machine_id(cfg)
        if act[0] == 'create':
            _x, section, kind, keys = act
            key = _plex.collection_create(cfg, mid, section, kind, prune.LEAVING_TITLE, keys)
            cols[section] = {'key': key, 'kind': kind, 'items': len(keys), 'pinned': None}
            added += len(keys)
            try:
                _plex.collection_describe(cfg, section, key, prune.LEAVING_SUMMARY)
            except _plex.PlexError as e:
                log.warning("Prune: Leaving Soon's description wasn't set (%s)", type(e).__name__)
                problems.append(f"Plex didn't take its description ({e}).")
            try:
                _plex.collection_pin(cfg, section, key)
                cols[section]['pinned'] = True
            except _plex.PlexError as e:
                log.warning("Prune: Leaving Soon wasn't put on Home (%s)", type(e).__name__)
                cols[section]['pinned'] = False
                problems.append(f"Plex didn't put it on Home ({e}). That needs Plex Pass on the "
                                "server's owner; it's still in the library's Collections.")
        else:
            _x, section, key, add, remove = act
            # Added first: Plex may drop a collection the moment it's empty.
            if add:
                _plex.collection_add(cfg, mid, key, add)
            for item in remove:
                _plex.collection_remove(cfg, key, item)
            added, removed = added + len(add), removed + len(remove)
            cols[section]['items'] = len(want[section][1])
    return added, removed


def _prune_leaving_take_out(cfg, split, old_keys, keep_on_failure=False):
    """Take stored Leaving Soon titles out of Plex: the first of `split(titles)`'s
    `(out, kept)`. Their items are the ones the update stored per title (`plex`);
    for titles stored before updates kept them, `old_keys(titles)` gives a list
    per title of its units' `join_watch` keys, and their items are found now. A
    collection left empty is deleted.

    Returns `(taken, problem)`: how many of them Plex held (None when no stored
    title was picked, so nothing was asked), and None, `'busy'` (an update held
    on past `_PRUNE_LEAVING_WAIT`) or what Plex said when it stopped answering.
    The titles leave the stored list either way, unless `keep_on_failure`: a
    title still in the library stays listed when Plex didn't answer, so the page
    goes on showing it as moved and Update takes it out. Raises nothing of
    Plex's; the caller's own outcome never depends on it."""
    import prune
    from watch import _plex
    if not split((db_get_meta(prune.LEAVING_KEY) or {}).get('titles'))[0]:
        return None, None
    if not _prune_leaving_lock.acquire(timeout=_PRUNE_LEAVING_WAIT):
        return 0, 'busy'
    try:
        state = db_get_meta(prune.LEAVING_KEY) or {}
        out, kept = split(state.get('titles'))
        if not out:
            return None, None
        # A title Plex couldn't find was never in the collection.
        held = [t for t in out if t.get('found') is not False]
        if not held:
            db_set_meta(prune.LEAVING_KEY, {**state, 'titles': kept})
            return 0, None
        cols = {str(s): dict(c) for s, c in (state.get('collections') or {}).items()
                if isinstance(c, dict) and c.get('key')}
        failed = None
        try:
            items = [i for t in held if 'plex' in t for i in t['plex'] or ()]
            older = [k for k in old_keys([t for t in held if 'plex' not in t]) if k] \
                if any('plex' not in t for t in held) else []
            if older:
                for placed in _prune_leaving_items(cfg, [prune.leaving_wanted(k) for k in older])[1]:
                    items += placed
            touched, seen = set(), set()
            for section, key in items:
                if str(section) in cols and (str(section), str(key)) not in seen:
                    seen.add((str(section), str(key)))
                    _plex.collection_remove(cfg, cols[str(section)]['key'], str(key))
                    touched.add(str(section))
            for section in sorted(touched):
                left = _plex.collection_items(cfg, cols[section]['key'])
                if left == []:
                    _plex.collection_delete(cfg, cols[section]['key'])
                if not left:
                    cols.pop(section)
                else:
                    cols[section]['items'] = len(left)
        except _plex.PlexError as e:
            log.warning("Prune: %d title(s) weren't taken out of Leaving Soon (%s)", len(held), type(e).__name__)
            failed = str(e)
        titles = state.get('titles') if failed and keep_on_failure else kept
        db_set_meta(prune.LEAVING_KEY, {**state, 'titles': titles, 'collections': cols})
        return len(held), failed
    finally:
        _prune_leaving_lock.release()


def _prune_leaving_drop(cfg, units, keys):
    """Take a title the delete has just emptied out of Leaving Soon (P21
    amendment 1): every stored title whose units were all deleted. `keys()` is
    the job's `join_watch` keys for the delete's units, a list per unit, for one
    stored before updates kept its items. Returns a sentence for the title's
    row, or None when it wasn't in Leaving Soon. The delete is done whatever
    Plex says: a title off the library leaves the stored list either way, and
    the next update takes out anything Plex still holds of it."""
    import prune
    taken, problem = _prune_leaving_take_out(
        cfg, lambda titles: prune.leaving_split(titles, units), lambda _titles: [keys()])
    if problem == 'busy':
        return "It's still in Leaving Soon in Plex, which was being updated; the next update takes it out."
    if problem:
        return f"It's still in Leaving Soon in Plex ({problem}); the next update takes it out."
    return 'Taken out of Leaving Soon in Plex.' if taken else None


def _prune_leaving_ignored(entries):
    """Take titles just ignored out of Leaving Soon (P21 amendment 3): every
    stored title any of whose units the ignored list now names, as one ignored
    unit takes its whole row off the page. Returns what the ignore answers with
    besides the list: `leaving` (the stored state after), `leaving_out` (how many
    titles Plex held) and `leaving_note` when Plex couldn't be changed; nothing
    when no stored title is ignored. The ignore is saved whatever Plex says."""
    import prune
    cfg = db_load_config()
    if not prune.prune_enabled(cfg):
        return {}
    # The page job's keys, for a title stored before updates kept its items.
    with _prune_lock:
        job = _prune_job['job']
        ctx = job['ctx'] if job and job.get('state') == 'done' and job.get('ctx') else None
    unit_keys = {json.dumps(list(u[:4])): ctx['keys'][i] for i, u in enumerate(ctx['units'])} if ctx else {}

    def old_keys(titles):
        return [[unit_keys[json.dumps(u)] for u in t.get('units') or () if json.dumps(u) in unit_keys]
                for t in titles]
    try:
        taken, problem = _prune_leaving_take_out(
            cfg, lambda titles: prune.leaving_ignored(titles, entries), old_keys, keep_on_failure=True)
    except Exception as e:
        log.warning("Prune: Leaving Soon wasn't checked after an ignore (%s)", type(e).__name__)
        return {'leaving_note': 'It may still be in Leaving Soon in Plex. Update in Plex, on its card, takes it out.'}
    if taken is None:
        return {}
    note = None
    if problem == 'busy':
        note = ('Leaving Soon in Plex was being updated, so it may still hold what you ignored. '
                'Update in Plex, on its card, takes it out.')
    elif problem:
        note = f"Leaving Soon in Plex still holds what you ignored ({problem}). Update in Plex, on its card, takes it out."
    return {'leaving': db_get_meta(prune.LEAVING_KEY) or None, 'leaving_out': 0 if problem else taken,
            'leaving_note': note}


@app.route('/api/workflows/prune/leaving', methods=['POST'])
@require_auth
def workflows_prune_leaving():
    """Make Plex's Leaving Soon hold these titles, or take it out of Plex (P21).

    `{generated_at, size, titles: [{units, title, sub}]}`: the page's top `size`
    candidates in its order. `titles: []` deletes the collections. The list has
    to be the one held here, as for a delete's check (409 `stale`). An ignored
    title, one with the keep label or tag, or one Plex couldn't place is left
    out (`skipped`): the page shows none of those as candidates, and the server
    doesn't take its word for it. Answers the stored state."""
    import prune
    from watch import _plex
    cfg = db_load_config()
    if not prune.prune_enabled(cfg):
        return jsonify({'status': 'error', 'message': 'Prune needs Plex set up'}), 400
    data = request.json or {}
    if not isinstance(data.get('titles'), list):
        return jsonify({'status': 'error', 'message': 'No titles were sent'}), 400
    posted = [t for t in data['titles'] if isinstance(t, dict)]
    if len(posted) > prune.LEAVING_MAX:
        return jsonify({'status': 'error', 'code': 'too_many',
                        'message': f'{prune.LEAVING_MAX} titles at most go in Leaving Soon.'}), 400
    # The page's pick of how many; a clear sends none and keeps the last one.
    size = data.get('size')
    size = size if isinstance(size, int) and not isinstance(size, bool) \
        and 0 < size <= prune.LEAVING_MAX else None
    titles, wanted, skipped = [], [], 0
    if posted:
        ctx, held = _prune_held_titles(cfg, data, posted)
        if ctx is None:
            return held
        ignored = db_get_meta(prune.IGNORED_KEY)
        # A title deleted since the list was built: a page left open from
        # before the delete would put it back.
        gone = {json.dumps(u) for u in _prune_gone_units()}
        for t in held:
            idx = ctx['groups'][t['_group']][0]
            facts = [ctx['facts'][i] for i in idx]
            if prune.ignored_by(ignored, t['units']) or any(f['kept'] for f in facts) \
                    or not all(f['in_plex'] for f in facts) \
                    or any(json.dumps(u) in gone for u in t['units']):
                skipped += 1
                continue
            titles.append({k: t[k] for k in ('units', 'title', 'sub')})
            wanted.append(prune.leaving_wanted([ctx['keys'][i] for i in idx]))
    if not _prune_leaving_lock.acquire(blocking=False):
        return jsonify({'status': 'error', 'code': 'busy',
                        'message': 'Leaving Soon is being updated already.'}), 409
    try:
        prev = db_get_meta(prune.LEAVING_KEY) or {}
        cols = {str(s): dict(c) for s, c in (prev.get('collections') or {}).items()
                if isinstance(c, dict) and c.get('key')}
        before = {s: dict(c) for s, c in cols.items()}
        problems = []
        try:
            want, placed = _prune_leaving_items(cfg, wanted)
            added, removed = _prune_leaving_sync(cfg, want, cols, problems)
        except _plex.PlexError as e:
            log.warning("Prune: Leaving Soon couldn't be updated (%s)", type(e).__name__)
            # What it made or lost before Plex stopped answering is kept, so the
            # next update finds it; the titles stay the last full update's.
            if cols != before:
                db_set_meta(prune.LEAVING_KEY, {**prev, 'collections': cols})
            return jsonify({'status': 'error', 'code': 'plex',
                            'message': f"{e}, so Leaving Soon wasn't updated. It may hold part of "
                                       'the new list: update it again once Plex answers.'}), 502
        now = datetime.now().isoformat(timespec='seconds')
        entries = prune.leaving_entries(
            prev.get('titles'), [{**t, 'found': bool(p), 'plex': p} for t, p in zip(titles, placed)], now)
        state = {'titles': entries, 'size': size or prev.get('size'), 'updated_at': now,
                 'collections': cols, 'problems': problems}
        db_set_meta(prune.LEAVING_KEY, state)
        log.info("Prune: Leaving Soon holds %d title(s) in %d collection(s): %d item(s) in, "
                 "%d out, %d left out", sum(map(bool, placed)), len(cols), added, removed, skipped)
        return jsonify({'status': 'success', 'leaving': state, 'skipped': skipped,
                        'added': added, 'removed': removed})
    finally:
        _prune_leaving_lock.release()


def _prune_live(cfg, ctx):
    """The client and Plex as they are now, or `_PruneStop` when either doesn't say."""
    import prune
    import watch
    try:
        rows, report = sources.list_torrents_detailed(cfg)
    except Exception as e:
        log.warning("Prune: the client could not be listed (%s)", type(e).__name__)
        raise _PruneStop('client_unavailable',
                         f"{_prune_client_name(cfg)} didn't answer, so nothing can be checked.") from e
    if (report or {}).get('instances_failed'):
        raise _PruneStop('client_unavailable',
                         "A torrent client instance didn't answer, so a torrent using these files could be missed.")
    for r in rows:
        r['reg'] = _reg(r)
    try:
        use = watch.in_use(cfg, ctx['facts_at'])
    except watch.WatchError as e:
        raise _PruneStop('plex_unavailable', f"{e}, so auditorr can't tell who's watching.") from e
    return {'rows': rows, 'index': prune.RootIndex(rows), 'use': use}


def _prune_check(cfg, ctx, t, live, last_seeders, reads=None):
    """One title, read live: ready to go, or refused and why. Changes nothing (P20).

    `t` is `{key, title, sub, units, _group}`. What's private to the server goes
    under `_` names: `_bind` is what the user is agreeing to (the arr's file
    ids and the torrents), which the execute's own read has to match; `_units`
    and `_members` are what it acts on. Cheapest first, and the arr before the
    client, whose file lists are a call per torrent.
    """
    import arr_prune
    import prune
    client = _prune_client_name(cfg)
    out = {k: t[k] for k in ('key', 'title', 'sub', 'units')}

    def refuse(code, message):
        return {**out, 'status': 'refused', 'code': code, 'message': message}
    if prune.ignored_by(db_get_meta(prune.IGNORED_KEY), t['units']):
        return refuse('ignored', "You've ignored it.")
    idx, regs, _extra = ctx['groups'][t['_group']]
    facts = [ctx['facts'][i] for i in idx]
    if any(f['kept'] for f in facts):
        return refuse('kept', 'It has your keep label or tag.')
    if not all(f['in_plex'] for f in facts):
        return refuse('unknown', "Plex couldn't place it, so nobody's plays can be read for it.")
    keys = {tuple(k) for i in idx for k in ctx['keys'][i]}
    if keys & live['use']['playing']:
        return refuse('playing', 'Someone is playing it right now.')
    if keys & live['use']['watched']:
        return refuse('watched', "It's been watched since the list was built.")

    # The arr: what it holds now, which has to be what the scan saw.
    units, library, names = [], [], set()
    reads = {} if reads is None else reads
    bins = ctx['bins']
    for i in idx:
        conn_id, service, arr_id, season, bytes_, files = ctx['units'][i][:6]
        try:
            conn = arr_prune.connection(cfg, service, conn_id)
            got = arr_prune.read_unit(cfg, conn, arr_id, season, cache=reads)
        except arr_prune.ArrError as e:
            return refuse('arr', str(e))
        names.add(conn['name'])
        if not got['files']:
            return refuse('no_files', f"{conn['name']} holds no files for it now. "
                                      'The next scan takes it off the list.')
        stats = _trump_stat_paths({}, [x['path'] for x in got['files']])
        if any(st is None or not st.st_ino for st in stats.values()):
            return refuse('unchecked', "A library file couldn't be read, so auditorr can't tell "
                                       'what deleting it does.')
        inodes = {(st.st_dev, st.st_ino): st.st_size for st in stats.values()}
        if len(inodes) != files or sum(inodes.values()) != bytes_:
            return refuse('files_changed', 'Its library files have changed since the last scan. '
                                           'Run a scan, then check it again.')
        queued = queue_records_for_item(cfg, service, conn_id, arr_id,
                                        episode_ids=[e['id'] for e in got['episodes']] or None,
                                        season_number=season)
        if queued is None:
            return refuse('arr', f"{conn['name']}'s download queue couldn't be read.")
        if queued:
            return refuse('queued', f"{conn['name']} has a download for it in its queue.")
        units.append({'unit': [conn_id, service, arr_id, season], 'conn': conn, 'read': got})
        if conn_id not in bins:
            bins[conn_id] = {'name': conn['name'],
                             **(arr_prune.recycle_bin(conn) or {'on': None, 'days': 0})}
        library += [(_norm_abs(p), st, bins[conn_id]['on']) for p, st in stats.items()]

    # The client: every torrent on these files, and nobody else's.
    tracker_of = dict(regs)
    remote, local = cfg.get('REMOTE_PATH', ''), cfg.get('LOCAL_PATH', '')
    lib_paths = {p for p, _st, _bin in library}
    as_client = [sources.remap_path(p, local, remote) for p in lib_paths]

    def near(rows, members):
        return (prune.near_torrents(rows, live['index'], members, as_client, ctx['new_since']),
                {'bounded': False})
    own = _removal_ownership(cfg, live['rows'], list(tracker_of), near=near, bound=_PRUNE_LISTING_BOUND)
    members = {_reg(g): g for group in own['groups'].values() for g in group}
    joined = any(k not in tracker_of for k in members)
    in_library = any(key not in members
                     and any(_norm_abs(sources.remap_path(p, remote, local)) in lib_paths
                             for p in listing or ())
                     for key, listing in own['paths'].items())
    if joined or in_library:
        return refuse('grew', 'A torrent added since the last scan uses its files. '
                              'Run a scan, then check it again.')
    going = set(members)
    if own['unknown'] or own['bounded'] or any(
            _removal_file_decision(own, k, going)[0] != 'delete' for k in going):
        return refuse('unchecked', f"{client} didn't give every file list, so another torrent "
                                   'could be using its files.')
    rows = [own['by_reg'][k] for k in sorted(going)]
    if any('moving' in str(r.get('state') or '').lower() for r in rows):
        return refuse('incomplete', 'One of its torrents is being moved.')
    if any(sources.torrent_complete(r.get('progress'), r.get('completion_on')) is not True for r in rows):
        return refuse('incomplete', "One of its torrents isn't complete: it's downloading, or being checked.")
    owed = prune.seed_time_owed(rows, tracker_of, cfg.get('PRUNE_TRACKER_RULES') or {})
    if owed:
        tracker, seeded, need = owed
        return refuse('hnr', f"Seeded {seeded} of the {need} days {tracker} asks for."
                      if seeded is not None else
                      f"{client} didn't say how long it's seeded, and {tracker} asks for {need} days.")
    few = next((r for r in rows if isinstance(r.get('num_complete'), int)
                and 0 < r['num_complete'] <= last_seeders), None)
    if few:
        n = few['num_complete']
        return refuse('seeders', f"{n} seeder{'s' if n != 1 else ''} on "
                                 f"{tracker_of.get(_reg(few)) or 'its tracker'}, counting you.")

    paths = {p for k in going for p in own['paths'][k]}
    torrents = [(_norm_abs(sources.remap_path(p, remote, local)), st)
                for p, st in _trump_stat_paths(cfg, paths).items()]
    space = prune.delete_space(library, torrents)
    if not space['now'] and not space['later']:
        return refuse('frees_nothing', 'Another link outside this title holds every file, '
                                       'so deleting it would free nothing.')
    return {
        **out, 'status': 'ready', 'code': None, 'message': None,
        'files': len(library), 'torrents': len(rows), 'arrs': sorted(names),
        'trackers': sorted({tracker_of[k] for k in going if tracker_of[k]}),
        'now': space['now'], 'later': space['later'], 'held': space['held'], 'extra': space['extra'],
        '_bind': (sorted((u['unit'][0], f['id']) for u in units for f in u['read']['files']),
                  sorted(going)),
        '_units': units, '_members': rows, '_files': space['files'],
    }


def _prune_plan_run(op, cfg):
    note_workflow_request_start()
    try:
        live = _prune_live(cfg, op['_ctx'])
        reads = {}
        for t in op['_titles']:
            if op['stopping']:
                op.update(state='error', code='stopped', message='The check was stopped.')
                return
            op['titles'].append(_prune_check(cfg, op['_ctx'], t, live, op['_last_seeders'], reads))
            op['done'] += 1
        op['bins'] = list(op['_ctx']['bins'].values())
        op['state'] = 'done'
        log.info("Prune: checked %d title(s), %d ready to delete", len(op['titles']),
                 sum(1 for t in op['titles'] if t['status'] == 'ready'))
    except _PruneStop as e:
        op.update(state='error', code=e.code, message=str(e))
    except Exception as e:
        log.exception("Prune: the check stopped")
        op.update(state='error', code='failed', message=f'The check stopped ({type(e).__name__}).')
    finally:
        op['finished_at'] = time.time()
        note_workflow_request_end()


def _prune_stale():
    return jsonify({'status': 'error', 'code': 'stale',
                    'message': "The list has changed since you opened it, so it's being read again. "
                               'Nothing was deleted.'}), 409


@app.route('/api/workflows/prune/plan', methods=['POST'])
@require_auth
def workflows_prune_plan():
    """Check titles for deletion: an operation to poll. Reads only (P20).

    `{generated_at, last_seeders, titles: [{units, title, sub}]}`. The list the
    page was built from has to be the one still held here, from the same scan
    and setup, at most `_PRUNE_FACTS_SECS` old: 409 `stale` otherwise, and the
    page reads it again. Works with deleting switched off, as a look at what
    would go."""
    cfg = db_load_config()
    data = request.json or {}
    posted = [t for t in (data.get('titles') or []) if isinstance(t, dict)]
    if not posted:
        return jsonify({'status': 'error', 'message': 'No title was picked'}), 400
    if len(posted) > _PRUNE_TITLES_MAX:
        return jsonify({'status': 'error', 'code': 'too_many',
                        'message': f'Pick {_PRUNE_TITLES_MAX} titles or fewer at a time.'}), 400
    ctx, titles = _prune_held_titles(cfg, data, posted)
    if ctx is None:
        return titles
    n = data.get('last_seeders')
    n = n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0
    with _prune_ops_lock:
        busy = _prune_running('execute')
        if busy:
            return jsonify({'status': 'error', 'code': 'busy', 'running': busy['id'],
                            'message': 'Prune is already deleting titles.'}), 409
        older = _prune_running('plan')
        if older:
            older['stopping'] = True
        op = _prune_new_op('plan', secrets.token_hex(8), len(titles), bins=[],
                           _ctx=ctx, _titles=titles, _last_seeders=n, _used=False)
    threading.Thread(target=_prune_plan_run, args=(op, cfg), daemon=True).start()
    return jsonify({'status': 'success', 'op': _prune_op_view(op)})


@app.route('/api/workflows/prune/op/<op_id>/status')
@require_auth
def workflows_prune_op_status(op_id):
    with _prune_ops_lock:
        op = _prune_ops.get(op_id)
        if op is None:
            return jsonify({'status': 'error', 'code': 'not_found',
                            'message': 'auditorr no longer has this. If it restarted while deleting, '
                                       'Deleted titles says how far each one got.'}), 404
        return jsonify({'status': 'success', 'op': _prune_op_view(op)})


@app.route('/api/workflows/prune/op/<op_id>/stop', methods=['POST'])
@require_auth
def workflows_prune_op_stop(op_id):
    """Stop after the title in hand: one deleted half way is worse than one more."""
    with _prune_ops_lock:
        op = _prune_ops.get(op_id)
        if op is None:
            return jsonify({'status': 'error', 'message': 'auditorr no longer has this.'}), 404
        op['stopping'] = True
        return jsonify({'status': 'success', 'op': _prune_op_view(op)})


@app.route('/api/workflows/prune/execute', methods=['POST'])
@require_auth
def workflows_prune_execute():
    """Delete a checked plan's ready titles: an operation to poll (P19).

    `{plan_id, operation_id}`. Needs `ALLOW_LIBRARY_DELETE`, and
    `ALLOW_CLIENT_DELETE` where a title has a torrent: a library file deleted
    while its torrent stays frees nothing. The page mints `operation_id` when
    the user confirms, and the same id again answers that operation, running or
    finished, and deletes nothing twice. A plan is used once."""
    cfg = db_load_config()
    data = request.json or {}
    op_id = _clean_token(data.get('operation_id'))
    if op_id is None:
        return jsonify({'status': 'error', 'message': 'No operation id'}), 400
    with _prune_ops_lock:
        known = _prune_ops.get(op_id)
        if known is not None:
            return jsonify({'status': 'success', 'op': _prune_op_view(known), 'replayed': True})
        busy = _prune_running('execute')
        if busy:
            return jsonify({'status': 'error', 'code': 'busy', 'running': busy['id'],
                            'message': 'Prune is already deleting titles.'}), 409
        plan = _prune_ops.get(str(data.get('plan_id') or ''))
        if plan is None or plan['kind'] != 'plan' or plan['state'] != 'done' or plan['_used'] \
                or time.time() - plan['finished_at'] > _PRUNE_PLAN_SECS:
            return jsonify({'status': 'error', 'code': 'stale',
                            'message': 'This check is out of date. Nothing was deleted: '
                                       'check the titles again.'}), 409
        ready = [t for t in plan['titles'] if t['status'] == 'ready']
        if not ready:
            return jsonify({'status': 'error', 'code': 'none_ready',
                            'message': 'None of these titles can be deleted.'}), 409
        if not cfg.get('ALLOW_LIBRARY_DELETE'):
            return jsonify({'status': 'error', 'code': 'library_delete_off',
                            'message': 'Deleting library files is off. Turn it on in Settings, '
                                       'under Media Server (Prune).'}), 403
        if any(t['torrents'] for t in ready) and not cfg.get('ALLOW_CLIENT_DELETE'):
            return jsonify({'status': 'error', 'code': 'client_delete_off',
                            'message': 'Deleting torrents is off. Turn it on in Settings, '
                                       'under Torrent Source.'}), 403
        plan['_used'] = True
        op = _prune_new_op('execute', op_id, len(ready), now=0, later=0, bins=plan['bins'],
                           triage_gone=[], _left_client=[], _ctx=plan['_ctx'], _last_seeders=plan['_last_seeders'])
        source = {t['key']: t for t in plan['_titles']}
        op['titles'] = [{'key': t['key'], 'title': t['title'], 'sub': t['sub'], 'units': t['units'],
                         'status': 'waiting', 'stage': None, 'message': None,
                         'files': t['files'], 'torrents': t['torrents'], 'now': 0, 'later': 0,
                         '_bind': t['_bind'], '_source': source[t['key']], '_deleted': False,
                         '_record': None}
                        for t in ready]
        plan['_ctx'] = plan['_titles'] = None   # a library's plays, no longer wanted here
    threading.Thread(target=_prune_execute_run, args=(op, cfg), daemon=True).start()
    return jsonify({'status': 'success', 'op': _prune_op_view(op), 'replayed': False})


def _prune_execute_run(op, cfg):
    note_workflow_request_start()
    try:
        for t in op['titles']:
            if op['stopping']:
                t.update(status='stopped', message='Stopped before this one. Nothing of it was deleted.')
                continue
            t.update(status='running', stage='recheck')
            try:
                _prune_delete(cfg, op, t)
            except _PruneStop as e:
                # What every title needs stopped answering, so the rest would be
                # refused the same way.
                t.update(status='refused', stage=None, message=f'{e} Nothing of it was deleted.')
                op['stopping'] = True
            except Exception as e:
                log.exception("Prune: a title's delete stopped part way")
                message = f'It stopped part way ({type(e).__name__}). The server log says where.'
                t.update(status='partial' if t['_deleted'] else 'failed', stage=None, message=message)
                if t['_record']:
                    # Kept even where nothing was deleted: it may be unmonitored
                    # by now, and the record is what brings it back.
                    t['_record'](status='partial' if t['_deleted'] else 'interrupted', message=message)
            op['done'] += 1
            op['now'] += t['now']
            op['later'] += t['later']
            log.info("Prune: a title %s: %d library file(s), %d torrent(s), %d bytes freed",
                     t['status'], t['files'], t['torrents'], t['now'] + t['later'])
    finally:
        op['_ctx'] = None
        # Before `state`: the page reads the answer once, when it says done.
        op['triage_gone'] = _triage_rows_gone(op['_left_client'])
        op['state'] = 'done'
        op['finished_at'] = time.time()
        note_workflow_request_end()
        if any(t['status'] in ('done', 'partial') for t in op['titles']):
            nudge_watchdog('titles deleted by Prune')


def _prune_record(op, t, fresh):
    """Write a title's record before anything is deleted, so a restart half way
    still says what was being done and can bring it back. Returns `(update, drop)`."""
    import prune
    rid = secrets.token_hex(6)
    names = list(dict.fromkeys(str(r['name']) for r in fresh['_members'] if r.get('name')))
    record = {
        'id': rid, 'op': op['id'], 'at': datetime.now().isoformat(timespec='seconds'),
        'deleted_at': None, 'status': 'running', 'message': None, 'regrabbed_at': None,
        'title': t['title'], 'sub': t['sub'], 'units': t['units'],
        'files': fresh['files'], 'torrents': fresh['torrents'], 'trackers': fresh['trackers'],
        'names': names[:10], 'now': 0, 'later': 0,
        'restore': [{'unit': u['unit'], 'monitored': u['read']['monitored'],
                     'season_monitored': u['read']['season_monitored'],
                     'episodes': u['read']['episodes']} for u in fresh['_units']],
    }
    db_update_meta(prune.HISTORY_KEY, lambda rows: ([record] + (rows or []))[:prune.HISTORY_MAX])

    def update(**fields):
        db_update_meta(prune.HISTORY_KEY, lambda rows: [
            {**r, **fields} if r.get('id') == rid else r for r in rows or []])

    def drop():
        db_update_meta(prune.HISTORY_KEY, lambda rows: [r for r in rows or [] if r.get('id') != rid])
    return update, drop


def _prune_rounds_credit(t):
    """One title on Rounds' Topiarist ladder (PRUNE P22), once every library
    file of it is gone: that's the part nothing takes back, so a torrent the
    client then keeps doesn't undo it. Prune's record is read for
    `rounds.seed_prune`, which counts the deletes made before this was built
    the first time a credit lands. A failure here is logged and never changes
    the delete."""
    import prune
    try:
        records = db_get_meta(prune.HISTORY_KEY) or []
        db_update_meta('ns_progress', lambda p: rounds.record_prune(
            p, units=len(t.get('units') or ()), records=records))
    except Exception as e:
        log.warning("Prune: the delete wasn't counted on Rounds (%s)", type(e).__name__)


def _prune_files_left(cfg, u, patient):
    """The unit's checked files that are still there: as the arr lists them, or,
    when it can't say, as the disk has them. `patient` waits while the number
    falls, since a delete whose answer timed out can still be running."""
    import arr_prune
    checked = {f['id']: f['path'] for f in u['read']['files']}

    def look():
        try:
            got = arr_prune.read_unit(cfg, u['conn'], u['unit'][2], u['unit'][3])
            return {f['id'] for f in got['files']} & set(checked)
        except arr_prune.ArrError:
            return {i for i, p in checked.items() if os.path.lexists(p)}
    left = look()
    for _ in range(30 if patient else 0):
        if not left:
            break
        time.sleep(2)
        now = look()
        if len(now) >= len(left):
            break
        left = now
    return left


def _prune_delete(cfg, op, t):
    """One title, start to finish: check, unmonitor, library, check, torrents (P19).

    Every ending sets `status`: `refused` and `failed` deleted nothing,
    `partial` deleted some, `done` all. The message says what's left and where.
    """
    import arr_prune
    ctx, client = op['_ctx'], _prune_client_name(cfg)
    fresh = _prune_check(cfg, ctx, t['_source'], _prune_live(cfg, ctx), op['_last_seeders'])
    if fresh['status'] != 'ready':
        t.update(status='refused', stage=None, message=f"{fresh['message']} Nothing of it was deleted.")
        return
    if fresh['_bind'] != t['_bind']:
        t.update(status='refused', stage=None,
                 message='Its files or torrents changed since you checked it. Nothing of it was deleted.')
        return
    update, drop = _prune_record(op, t, fresh)
    t['_record'] = update

    def undo(units):
        """Put monitoring back on units that kept every file. Says so if it can't."""
        missed = []
        for u in units:
            try:
                arr_prune.monitor(u['conn'], u['unit'][2], u['unit'][3], u['read'], with_files=False)
            except arr_prune.ArrError:
                missed.append(u['conn']['name'])
        return f' {missed[0]} may still have it unmonitored: check it there.' if missed else ''

    t['stage'] = 'unmonitor'
    units = fresh['_units']
    for i, u in enumerate(units):
        try:
            arr_prune.unmonitor(u['conn'], u['unit'][2], u['unit'][3])
        except arr_prune.ArrError as e:
            note = undo(units[:i + 1])
            drop()
            t.update(status='failed', stage=None, message=f'{e} Nothing of it was deleted.{note}')
            return

    t['stage'] = 'library'
    error, whole = None, []
    for i, u in enumerate(units):
        failed, of = None, len(u['read']['files'])
        try:
            arr_prune.delete_files(u['conn'], [f['id'] for f in u['read']['files']])
        except arr_prune.ArrError as e:
            failed = str(e)
        left = len(_prune_files_left(cfg, u, patient=bool(failed)))
        if left < of:
            t['_deleted'] = True
            update(deleted_at=datetime.now().isoformat(timespec='seconds'))
        if left:
            error = failed or f"{u['conn']['name']} still holds {left} of its {of} library files."
            whole = units[i + (left < of):]
            break
    if error:
        note = undo(whole)
        if not t['_deleted']:
            drop()
            t.update(status='failed', stage=None, message=f'{error} Nothing of it was deleted.{note}')
            return
        _prune_measure(t, fresh)
        message = f'{error} The rest are deleted, and its torrents were left alone.{note}'
        t.update(status='partial', stage=None, message=message)
        update(status='partial', message=message, now=t['now'], later=t['later'])
        return

    t['stage'] = 'torrents'
    _prune_rounds_credit(t)
    trouble = _prune_remove_torrents(cfg, ctx, fresh, gone=op['_left_client'])
    _prune_measure(t, fresh)
    # Every library file is gone, so it's out of Leaving Soon too (P21
    # amendment 1). Said on the row only: in the record it would go stale.
    try:
        leaving = _prune_leaving_drop(
            cfg, t['units'], lambda: [ctx['keys'][i] for i in ctx['groups'][t['_source']['_group']][0]])
    except Exception as e:
        # The delete is done: nothing here may report it as anything else.
        log.warning("Prune: Leaving Soon wasn't checked after a delete (%s)", type(e).__name__)
        leaving = 'It may still be in Leaving Soon in Plex; the next update takes it out.'
    if trouble:
        message = (f'Its library files are deleted, but {trouble} Check {client}: '
                   'Triage lists any still there after the next scan.')
        t.update(status='partial', stage=None, message=' '.join(filter(None, [message, leaving])))
        update(status='partial', message=message, now=t['now'], later=t['later'])
        return
    short = fresh['now'] + fresh['later'] - t['now'] - t['later']
    message = 'Some of its files are still on disk, so it freed less than expected.' if short > 0 else None
    t.update(status='done', stage=None, message=' '.join(filter(None, [message, leaving])) or None)
    update(status='done', message=message, now=t['now'], later=t['later'])


def _prune_remove_torrents(cfg, ctx, fresh, gone):
    """Remove a title's torrents with their files, or say why not. `gone` is
    added every registration that left the client.

    Checked again first (S01): the arr's delete can take minutes, and a torrent
    added onto these files since would lose them."""
    import prune
    if not fresh['_members']:
        return None
    client = _prune_client_name(cfg)
    try:
        rows, report = sources.list_torrents_detailed(cfg)
    except Exception as e:
        log.warning("Prune: the client could not be listed before a removal (%s)", type(e).__name__)
        return f"{client} didn't answer when it was asked again, so its torrents weren't removed."
    if (report or {}).get('instances_failed'):
        return ("a torrent client instance didn't answer when it was asked again, "
                "so its torrents weren't removed.")
    for r in rows:
        r['reg'] = _reg(r)
    index = prune.RootIndex(rows)
    regs = [_reg(m) for m in fresh['_members']]
    listed = {r['reg'] for r in rows}
    live = [k for k in regs if k in listed]
    if not live:
        return None

    def near(rs, members):
        return prune.near_torrents(rs, index, members, (), ctx['new_since']), {'bounded': False}
    own = _removal_ownership(cfg, rows, live, near=near, bound=_PRUNE_LISTING_BOUND)
    going = {_reg(g) for group in own['groups'].values() for g in group}
    if going - set(regs):
        return "another torrent started using its files meanwhile, so its torrents weren't removed."
    if any(_removal_file_decision(own, k, going)[0] != 'delete' for k in live):
        return (f"{client} didn't give every file list when it was asked again, "
                "so its torrents weren't removed.")
    try:
        sources.remove_torrents(cfg, [{'hash': own['by_reg'][k]['hash'],
                                       'instance_id': own['by_reg'][k].get('instance_id')} for k in live],
                                delete_files=True)
    except sources.SourceConnectionError as e:
        log.warning("Prune: the client refused a removal (%s)", type(e).__name__)
    outcomes = _removal_outcomes(cfg, live, rows)
    gone += [k for k, o in outcomes.items() if o in ('removed', 'already_gone')]
    left = [o for o in outcomes.values() if o in ('still_listed', 'unknown')]
    if left:
        return f"{len(left)} of its {len(live)} torrents couldn't be confirmed gone."
    return None


def _prune_measure(t, fresh):
    """What the delete freed, read off the disk: a client can take a moment to
    delete after it answers, so a path still there is looked at a few times."""
    import prune
    for attempt in range(6):
        t['now'], t['later'] = prune.space_freed(fresh['_files'], os.path.lexists)
        if attempt == 5 or t['now'] + t['later'] >= fresh['now'] + fresh['later']:
            return
        time.sleep(1)


@app.route('/api/workflows/prune/regrab', methods=['POST'])
@require_auth
def workflows_prune_regrab():
    """Bring a deleted title back: monitor it again and have its arr search (P19).

    `{id}`, a record's. The arr picks the release, by its own profile, as for
    any title. Needs no delete permission: it downloads."""
    import arr_prune
    import prune
    cfg = db_load_config()
    rid = str((request.json or {}).get('id') or '')
    record = next((r for r in db_get_meta(prune.HISTORY_KEY) or [] if r.get('id') == rid), None)
    if record is None:
        return jsonify({'status': 'error', 'message': "auditorr no longer has this title's record."}), 404
    asked, problems = [], []
    for before in record.get('restore') or []:
        conn_id, service, arr_id, season = before['unit']
        try:
            conn = arr_prune.connection(cfg, service, conn_id)
            now = arr_prune.read_unit(cfg, conn, arr_id, season)
            if service == 'sonarr' and not now['monitored']:
                problems.append(f"{conn['name']} doesn't monitor the series, and its search skips one "
                                "it doesn't. Monitor the series there, then try again.")
                continue
            arr_prune.monitor(conn, arr_id, season, before)
            arr_prune.search(conn, arr_id, season)
            asked.append(conn['name'])
        except arr_prune.ArrError as e:
            problems.append(str(e))
    problems = list(dict.fromkeys(problems))
    log.info("Prune: re-grab asked for %d unit(s), %d problem(s)", len(asked), len(problems))
    if not asked:
        return jsonify({'status': 'error', 'message': ' '.join(problems) or 'Nothing to bring back.'}), 502
    at = datetime.now().isoformat(timespec='seconds')
    db_update_meta(prune.HISTORY_KEY, lambda rows: [
        {**r, 'regrabbed_at': at} if r.get('id') == rid else r for r in rows or []])
    return jsonify({'status': 'success', 'searching': sorted(set(asked)), 'problems': problems,
                    'pruned': _prune_page_state(cfg)['pruned']})


def _media_server_cfg(data):
    """The config with the form's media-server fields over it, secrets kept when
    the form sends them blank or `__stored__` (a test before saving)."""
    cfg = db_load_config()
    for k in ('PLEX_URL', 'PLEX_PATH', 'PLEX_LOCAL_PATH', 'TAUTULLI_URL', 'MEDIA_PATH'):
        if k in data:
            cfg[k] = str(data.get(k) or '').strip()
    for k in ('PLEX_TOKEN', 'TAUTULLI_API_KEY'):
        v = data.get(k)
        if v and v != '__stored__':
            cfg[k] = str(v).strip()
    return cfg


@app.route('/api/workflows/prune/test', methods=['POST'])
@require_auth
def workflows_prune_test():
    """Config's test for Plex and Tautulli (`watch.test_connection`)."""
    import watch
    cfg = _media_server_cfg(request.json or {})
    for key, label in (('PLEX_URL', 'Plex URL'), ('TAUTULLI_URL', 'Tautulli URL')):
        problem = url_problem(label, cfg.get(key))
        if problem:
            return jsonify({'status': 'error', 'message': problem}), 400
    if not watch.configured(cfg):
        return jsonify({'status': 'error', 'message': 'Plex needs an address and a token'}), 400
    return jsonify({'status': 'success', **watch.test_connection(cfg)})


@app.route('/api/workflows/prune/accounts', methods=['POST'])
@require_auth
def workflows_prune_accounts():
    """Every account the history source knows, for Config's viewer picks.

    Names are personal: this answers the page and nothing else, and nothing
    here is logged."""
    import watch
    cfg = _media_server_cfg(request.json or {})
    if not watch.configured(cfg):
        return jsonify({'status': 'error', 'message': 'Plex needs an address and a token'}), 400
    try:
        source, accounts = watch.accounts(cfg)
    except watch.WatchError as e:
        return jsonify({'status': 'error', 'message': str(e)}), 502
    return jsonify({'status': 'success', 'source': source, 'accounts': accounts})


# Generate runs, keyed by id (B4). This was one process-wide slot: navigating
# away lost the only handle to a run while its searches carried on against the
# user's indexers, a second tab's Generate silently stopped the first tab's
# half-finished run, and a finished run's full result set stayed resident until
# the next run replaced it.
_gen_jobs = {}
_gen_jobs_lock = threading.Lock()
_GEN_JOB_TTL = 3600       # a finished run stays readable, and reattachable, for an hour
_GEN_JOBS_KEPT = 3        # and at most this many finished runs are kept, newest first
_GEN_ABANDON_SECS = 600   # a running job nobody has polled for this long stops itself


def _sweep_gen_jobs(now=None):
    """Drop finished runs past their TTL or beyond the newest `_GEN_JOBS_KEPT`.

    Callers hold `_gen_jobs_lock`. A running job is never swept — it ends by
    finishing, by a stop, or by nobody polling it for `_GEN_ABANDON_SECS`.
    """
    now = now or time.time()
    finished = sorted((j for j in list(_gen_jobs.values()) if j.get('finished_at')),
                      key=lambda j: j['finished_at'], reverse=True)
    for i, job in enumerate(finished):
        if i >= _GEN_JOBS_KEPT or now - job['finished_at'] > _GEN_JOB_TTL:
            _gen_jobs.pop(job['id'], None)


def _running_gen_job():
    return next((j for j in list(_gen_jobs.values()) if j['status'] == 'running'), None)


def _gen_job_running_response(job):
    """Refused, not replaced: a new run never stops somebody else's (B4).

    `under` is the running one's library-map folder, so a map click that finds
    its own title's search running can show it without saying it's another (B17).
    """
    return jsonify({'status': 'error', 'code': 'job_running', 'job_id': job['id'],
                    'under': (job.get('filters') or {}).get('under'),
                    'message': 'A search is already running — showing it instead.'}), 409


def _gen_parse_season(path):
    """The filename's season, as a *label* for an episode Sonarr gave no season.

    Never evidence of coverage: a pack is only ever searched for a season Sonarr
    itself numbered (B1). It misses daily series, anime absolute numbering and
    `S01.E02`, which is why the season is read off the arr's record first (B8).
    """
    m = re.search(r'[Ss](\d{1,2})[Ee]', os.path.basename(str(path or '')))
    return int(m.group(1)) if m else None


def _sonarr_season_coverage(arr_media):
    """How many episode files each Sonarr holds per season — B1's denominator.

    Returns `(held, unknown)`. `held[(connection_id, arr_id, season)]` counts the
    episode-file records the arr reported in that season; `unknown` is the set of
    `(connection_id, arr_id)` series with at least one record whose season the
    arr did not report.

    The unit is **files the arr holds**, not episodes the season has. A season
    still airing is fully covered the moment every file the arr holds is
    unseeded — the case a pack search was written for, and there it is strictly
    right: nothing was seeded, so nothing is orphaned by replacing it.

    A series in `unknown` has no season that can be proven covered: the record
    with no season could sit in any of them, seeded, and a pack would replace it.
    """
    held, unknown = {}, set()
    for item in arr_media:
        if item.get('service') != 'sonarr':
            continue
        series = (item.get('connection_id'), item.get('arr_id'))
        season = item.get('season_number')
        if season is None:
            unknown.add(series)
        else:
            key = series + (season,)
            held[key] = held.get(key, 0) + 1
    return held, unknown


def _backfill_search(group, episode_id=None):
    """The release search for one candidate — the only place a scope becomes a query.

    The same dict is what `acquire_releases` is re-asked with when a grab has to
    be retried, so a retry can never widen an episode row into a pack search by
    rebuilding the query from a season number the row merely displays.
    """
    params = {'service': group['arr_service'], 'connection_id': group['arr_connection_id'],
              'arr_id': group['arr_id']}
    if group['scope'] == 'season':
        params['season_number'] = group['season_number']
    elif group['scope'] == 'episode':
        eid = episode_id or group.get('episode_id')
        if eid:
            params['episode_id'] = eid
        params['path'] = group['rep_path']
    return params


def _backfill_group(scope, files, season=None, held=None, unseeded=None):
    """One searchable Backfill candidate, built from the resolved files it covers."""
    first = files[0]
    group = {k: first[k] for k in ('arr_service', 'arr_connection_id', 'arr_id',
                                   'arr_title', 'arr_url', 'file_quality', 'file_hdr')}
    conn, arr_id = first['arr_connection_id'], first['arr_id']
    if scope == 'movie':
        key = f'{conn}_{arr_id}'
    elif scope == 'season':
        key = f'{conn}_{arr_id}_S{season}'
    else:
        ident = first['file_id'] if first.get('file_id') is not None else first['path']
        key = f'{conn}_{arr_id}_S{season}_F{ident}'
    episode_numbers, episode_id = [], None
    if scope == 'episode':
        episode_numbers = first['episode_numbers'] or season_episodes_from_name(first['path'])[1]
        episode_id = first['episode_ids'][0] if first['episode_ids'] else None
    group.update({
        'key':             key,
        'scope':           scope,
        'path':            first['path'],
        'rep_path':        first['path'],
        'season_number':   season,
        'episode_numbers': episode_numbers,
        'episode_id':      episode_id,
        'file_count':      len(files),
        'total_size':      sum(c['size'] for c in files),
        # The arr's own ids for the files this candidate is about. The import
        # watch scopes a force import to their episodes (B11), and that join
        # has to happen before the grab replaces them.
        'file_ids':        [c['file_id'] for c in files if c.get('file_id') is not None],
        # The two numbers the pack-or-episode decision was made on, so a row can
        # say why an episode was not searched as part of its season.
        'season_files_held':     held,
        'season_files_unseeded': unseeded,
        # B16: what "your file or better" is measured against. A pack covers
        # every file of its season, so it's the lowest of them: the floor then
        # hides only a release worse than everything you hold, never one a file
        # in the season is at (a season whose profile was lowered part-way).
        'floor_quality':   _lowest_quality(c.get('file_quality') for c in files),
    })
    return group


def _parsed_quality(quality_name):
    """An arr quality name as `compare_release_quality`'s parsed side."""
    res, src = parse_quality_name(quality_name)
    return {'resolution': res, 'source': src}


def _lowest_quality(names):
    """The lowest of some arr quality names, or `''` where none is readable.

    Ordered as Triage compares a release with a library file (resolution, then
    source). A name that can't be placed is skipped, never taken as the lowest.
    """
    lowest = ''
    for name in names:
        res, src = parse_quality_name(name)
        if not (res or src):
            continue
        if not lowest or compare_release_quality(_parsed_quality(name), lowest) == 'lower':
            lowest = name
    return lowest


def _below_floor(release, floor):
    """Is this release positively worse than `floor`? (B16, "your file or better")

    Only `lower` hides it: a release or a file whose quality can't be read is
    `unknown` and stays, because a filter the user didn't choose mustn't empty a
    row on a guess.
    """
    return bool(floor) and compare_release_quality(
        _parsed_quality(release.get('quality_name')), floor) == 'lower'


# How many distinct qualities an empty row names as hidden (B16).
_EMPTY_QUALITIES_MAX = 4


def _quality_labels(rows):
    """Distinct `quality HDR` labels of some releases, first seen first, bounded."""
    out = []
    for r in rows:
        label = f"{r.get('quality_name') or 'Unknown'} {r.get('hdr') or ''}".strip()
        if label not in out:
            out.append(label)
            if len(out) == _EMPTY_QUALITIES_MAX:
                break
    return out


def _backfill_empty(report, rows, in_scope, download_from, seeding_on, quality, floor):
    """Why a candidate's search came back with nothing to offer (B16).

    The row said "No releases found" whatever happened, so a Resolution chip
    left on 2160p from an earlier run read the same as an empty tracker: on the
    box, one tracker had both 1080p packs of a season and the row said none existed
    (BACKFILL B2 recorded the same silence for the Source chip). Counted in the
    order the run filters, each stage over what reached it, and asked for only
    when the row is empty, so a row with releases costs nothing more.

    `quality` is the run's res/source/HDR chips; `floor` the candidate's
    `floor_quality` when the run asked for "your file or better", else `''`.
    """
    on_indexers = _apply_release_filters(in_scope, download_from, seeding_on)
    chosen = _apply_release_filters(on_indexers, [], [], **quality)
    kept = {id(r) for r in chosen}
    hidden = [r for r in on_indexers if id(r) not in kept]
    below = [r for r in chosen if _below_floor(r, floor)]
    return {
        'returned':        report.get('returned', len(rows)),
        'usenet':          report.get('usenet', 0),
        'other_title':     report.get('other_title', 0) + report.get('unidentified', 0),
        'out_of_scope':    len(rows) - len(in_scope),
        'indexers':        len(in_scope) - len(on_indexers),
        'quality':         len(hidden),
        'quality_names':   _quality_labels(hidden),
        'below_floor':     len(below),
        'below_floor_names': _quality_labels(below),
        'floor':           floor or None,
    }


def _resolve_backfill(cfg):
    """Backfill's candidates — resolved, scoped and grouped — plus the file counts.

    The one computation behind both `acquire_candidates` (what the page counts)
    and `generate` (what gets searched), so the number on the button and the
    searches that run cannot disagree (B7b).

    Sonarr files are bucketed by `(connection, series, season)` — ids are
    per-instance (#22) and the season is Sonarr's own (B8) — and a bucket becomes
    **one season-pack candidate only if it covers the season**: every episode
    file the arr holds in that season is unseeded. Otherwise each file is its own
    episode candidate (B1). A pack search for a partly seeded season downloads
    the whole season and then force-imports it over the files that were already
    hardlinked, orphaning every one of their torrents. Where coverage cannot be
    established — the arr reported no season on this file, or on any file of the
    series — the answer is per-episode, never a pack: a missing count read as
    "covers the season" is precisely the harm.

    **Rows, errors and root folders come from one snapshot** (S11, Phase 14),
    and the errors ride the result as `arr_errors`. They were read through the
    accessors straight after this fetch, which under gunicorn's eight threads
    describe whichever fetch landed last — another request's.
    """
    media_files = db_load_file_results('media')
    arr_media, arr_errors, arr_roots = fetch_arr_media_index_with_roots(cfg)
    media_root = cfg.get('MEDIA_PATH', '')

    # The scan's Unmanaged stamp keys on the same (`arr.media_path_key`), so
    # the map's Not seeded is exactly what this can search.
    _norm = media_path_key

    arr_index = {}
    for item in arr_media:
        key = _norm(item.get('path', ''))
        if key:
            arr_index[key] = item
    held, unknown_series = _sonarr_season_coverage(arr_media)
    conns = normalize_arr_connections(cfg)
    root_labels = _root_folder_labels(conns, arr_roots)

    svc_slug = {'sonarr': '/series/', 'radarr': '/movie/'}
    conn_by_id = {c['id']: c for c in conns}

    # Encounter order is kept so ties under the chosen sort land as they did.
    order, seasons, folder_of = [], {}, {}
    resolved = unresolved = unresolved_video = 0
    # B9's optional half: unmatched video names, first path per name, bounded.
    unmatched_names = {}
    for f in media_files:
        if f.get('excluded') or [t for t in (f.get('trackers') or []) if t != 'None']:
            continue
        rel_path = f.get('path', '')
        abs_path = _norm(os.path.join(media_root, rel_path) if not os.path.isabs(rel_path) else rel_path)
        arr_item = arr_index.get(abs_path)
        if not arr_item:
            unresolved += 1
            # B9: a subtitle or a poster failing to match is normal — no arr
            # indexes them. A *video* failing to match is the number worth
            # acting on, and is usually a path-mapping mismatch.
            if os.path.splitext(rel_path)[1].lower() in VIDEO_EXTENSIONS:
                unresolved_video += 1
                if len(unmatched_names) < _UNMATCHED_NAMES_MAX:
                    unmatched_names.setdefault(posixpath.basename(abs_path), rel_path)
            continue
        resolved += 1
        service  = arr_item.get('service', '')
        conn_id  = arr_item.get('connection_id', '')
        arr_id   = arr_item.get('arr_id')
        t_slug   = arr_item.get('titleSlug') or arr_item.get('title_slug')
        conn     = conn_by_id.get(conn_id)
        base_url = link_base(conn) if conn else ''
        slug     = svc_slug.get(service, '/')
        # Matched on the arr-side path, which is what a root folder is written in.
        folder_of[rel_path] = _root_folder_of(
            root_labels, conn_id,
            str(arr_item.get('arr_path') or arr_item.get('path') or '').replace('\\', '/'))
        c = {
            'path': rel_path, 'size': f.get('size') or 0,
            'arr_service': service, 'arr_connection_id': conn_id,
            'arr_id': arr_id, 'arr_title': arr_item.get('title', ''),
            'arr_url': (base_url + slug + t_slug) if t_slug else (base_url + slug + str(arr_id) if arr_id else base_url),
            'file_id': arr_item.get('file_id'),
            'episode_ids': list(arr_item.get('episode_ids') or []),
            'episode_numbers': list(arr_item.get('episode_numbers') or []),
            'file_quality': arr_item.get('file_quality_name', ''),
            'file_hdr': arr_item.get('file_hdr', ''),
        }
        if service != 'sonarr':
            order.append(('movie', c))
            continue
        season = arr_item.get('season_number')
        if season is None:
            order.append(('loose', c))
            continue
        bucket = (conn_id, arr_id, season)
        if bucket not in seasons:
            seasons[bucket] = []
            order.append(('season', bucket))
        seasons[bucket].append(c)

    groups = []
    for kind, ref in order:
        if kind == 'movie':
            groups.append(_backfill_group('movie', [ref]))
        elif kind == 'loose':
            # No season from the arr: the filename is only a label here, never
            # evidence of coverage.
            groups.append(_backfill_group('episode', [ref], season=_gen_parse_season(ref['path'])))
        else:
            files = seasons[ref]
            n_held = held.get(ref)
            covered = (ref[:2] not in unknown_series and n_held is not None
                       and len(files) == n_held)
            if covered:
                groups.append(_backfill_group('season', files, season=ref[2],
                                              held=n_held, unseeded=len(files)))
            else:
                groups.extend(_backfill_group('episode', [c], season=ref[2],
                                              held=n_held, unseeded=len(files))
                              for c in files)
    for g in groups:
        g['search'] = _backfill_search(g)
        g['folder'] = folder_of.get(g['rep_path'], 'Other')
    return {'groups': groups, 'resolved_count': resolved, 'unresolved_count': unresolved,
            'unresolved_video_count': unresolved_video, 'arr_errors': arr_errors,
            'unmatched_example': _unmatched_example(unmatched_names, arr_media, conn_by_id)}


# How many unmatched video names `_resolve_backfill` keeps looking for. One
# example is all the page shows; the bound only stops a library with every video
# unmatched (a broken mapping, the case this is for) holding every name.
_UNMATCHED_NAMES_MAX = 200

# The most grabbed-candidate keys a generate request may name (B6). A page holds
# them only until the audit lands, so this is a sanity bound, not a working one.
_EXCLUDE_KEYS_MAX = 2000

# The most names a run's recorded filters keep per list (B17). An indexer, root
# folder or chip list holds a handful; this only bounds what a status poll sends.
_GEN_FILTER_NAMES_MAX = 50


def _gen_run_filters(under, folders, title_search, min_file, res_filter, source_filter,
                     hdr_filter, download_from, seeding_on):
    """What a generate run narrows by, said by the run (B17).

    A page that picks a run up later (the sidebar, another tab, a refused second
    run) can't know these from its own state, and a run from the library map
    never showed its settings, so `/generate/status` carries them. Only what
    narrows the run, and an empty list is no restriction. Release ranking and
    priority only order it, and the grabbed keys (B6) are the page's own.
    """
    def names(v):
        return [x for x in v if isinstance(x, str)][:_GEN_FILTER_NAMES_MAX] if isinstance(v, list) else []
    return {'under': under or None, 'folders': names(folders),
            'title_search': title_search or None,
            'min_quality': 'file' if min_file else None,
            'res_filter': names(res_filter), 'source_filter': names(source_filter),
            'hdr_filter': names(hdr_filter),
            'download_from': names(download_from), 'seeding_on': names(seeding_on)}


def _unmatched_example(unmatched_names, arr_media, conn_by_id):
    """One unmatched video beside the arr's own path for a file of the same name (B9).

    BACKFILL B9's optional half: *"show one unmatched video path next to the
    arr's own path for the same title — the mismatch is usually obvious the
    moment the two are on screen together."* Matched by **file name**, not by a
    title guess: a path mapping moves the folder and leaves the name, so the
    arr's file of the same name is the one it would have matched, and where no
    arr file shares the name there is nothing to show — a title parse would be a
    claim the page cannot back. The media index is the one this request already
    fetched; nothing is called for it.

    `arr_path` is the arr's own spelling (before any remote-path mapping). Paths
    here reach the page and nowhere else: never a log line, never
    `/api/debug/report`.
    """
    if not unmatched_names:
        return None
    for item in arr_media:
        path = str(item.get('path') or '').replace('\\', '/')
        rel_path = unmatched_names.get(posixpath.basename(path)) if path else None
        if rel_path is None:
            continue
        conn = conn_by_id.get(item.get('connection_id')) or {}
        return {'path': rel_path,
                'arr_path': str(item.get('arr_path') or item.get('path') or '').replace('\\', '/'),
                'service': item.get('service', ''),
                'connection_name': conn.get('name') or item.get('connection_name') or ''}
    return None


def _root_folder_labels(conns, roots):
    """`{connection_id: [(root, label), ...]}`, longest root first (B10).

    The folder chips used to be the first path segment below MEDIA_PATH, taken
    over resolved candidates and headed "Root Folders" — auditorr had never
    asked an arr for its root folders. They collapsed when the real roots sat
    deeper than one level and were named after a directory rather than the thing
    configured in Sonarr/Radarr. These are each arr's own `/api/v3/rootfolder`
    paths, labelled verbatim; the instance name is added only where two
    instances configure the same path string, which would otherwise be one chip
    covering two libraries. A connection whose root folders could not be read
    contributes nothing, so its files land in `Other` rather than silently
    defining a root from their first segment.
    """
    name_of = {c['id']: c.get('name') or c['id'] for c in conns}
    owners = {}
    for conn_id, paths in (roots or {}).items():
        for p in paths or []:
            owners.setdefault(p, set()).add(conn_id)
    labels = {}
    for conn_id, paths in (roots or {}).items():
        labels[conn_id] = [
            (p, p if len(owners[p]) == 1 else f'{p} ({name_of.get(conn_id, conn_id)})')
            for p in sorted(paths or [], key=lambda p: (-len(p), p))
        ]
    return labels


def _root_folder_of(labels, conn_id, arr_path):
    """The label of the longest root holding `arr_path`, on whole path segments."""
    for root, label in labels.get(conn_id) or []:
        if arr_path == root or arr_path.startswith(root + '/'):
            return label
    return 'Other'


def _release_in_scope(release, scope, episode_numbers, season=None, episode_ids=None):
    """May this release be offered for a candidate of this scope? (B1, at the release)

    An episode candidate exists *because* part of its season is already seeded,
    so a release covering more than the candidate's own file replaces library
    files other torrents are hardlinked to — B1's harm, reached through the
    results list instead of the search path. The episode search alone does not
    prevent it: interactive search returns rejected releases alongside approved
    ones (a pack in an episode search comes back flagged, not absent), and a grab
    through `/api/v3/release` bypasses the rejection.

    Only what a release *says* it covers is acted on — the pack flag, or episode
    numbers outside the candidate's. One that reports no episode numbers (daily
    and absolute-numbered series) is kept: refusing those would empty the
    workflow for exactly the libraries B8 was written for, and the import watch
    scopes by episode id as well (B11). Where the candidate's own episodes are
    unknown, a release that names episodes cannot be shown to fit, so it goes.

    **Episode sets, not counts** (the outside review's amendment 1, decision 5
    (a), Phase 14). Two shapes got through all three of B1's layers:

    * **Part of a file.** The rule was `covers <= mine`, so a two-episode file
      (S01E01E02) was offered an S01E01 release — and Sonarr's upgrade recycles
      every existing file of the episodes it imports, so grabbing it deletes the
      whole two-episode file and leaves E02 with none. The release must cover
      exactly the file's episodes.
    * **Another season.** `mappedEpisodeNumbers` is numbers alone, so S02E05 and
      the special S00E05 read as covering S01E05, and an S02 pack passed on an S01
      pack row. The release's mapped season must be the candidate's — on both
      scopes — wherever Sonarr mapped one.

    Where Sonarr names the mapped episodes by id and the candidate's are known,
    those ids decide outright. Nothing unmapped is refused that was offered
    before: a release with no mapped season or numbers still stands.
    """
    mapped_season = release.get('mapped_season')
    if scope == 'season':
        return mapped_season is None or season is None or mapped_season == season
    if scope != 'episode':
        return True
    if release.get('full_season'):
        return False
    if mapped_season is not None and season is not None and mapped_season != season:
        return False
    mapped_ids = set(release.get('mapped_episode_ids') or [])
    if mapped_ids and episode_ids:
        return mapped_ids == set(episode_ids)
    covers = set(release.get('episode_numbers') or [])
    if not covers:
        return True
    mine = set(episode_numbers or [])
    return bool(mine) and covers == mine


def _episode_scope(cfg, candidate, cache):
    """`(episode_id, episode_numbers, episode_ids)` for an episode candidate, off Sonarr's own join.

    The media index cannot answer this — `/api/v3/episodefile` carries no episode
    ids — so it is joined in from the series' episode list by file id, once per
    series per job (`cache`). Falls back to what the candidate already carries
    (the filename parse) when the join is unavailable, which is where the search
    has always come from. `episode_ids` is every episode the file holds (amendment
    1: the release gate compares sets), `[]` where the join did not answer.
    """
    episode_id = candidate.get('episode_id')
    numbers = candidate.get('episode_numbers') or []
    file_id = next(iter(candidate.get('file_ids') or []), None)
    if episode_id or file_id is None:
        return episode_id, numbers, [episode_id] if episode_id else []
    series = (candidate['arr_connection_id'], candidate['arr_id'])
    if series not in cache:
        cache[series] = sonarr_episodes_by_file(cfg, *series)
    eps = (cache[series] or {}).get(file_id)
    if not eps:
        return episode_id, numbers, []
    return eps[0][0], [e[2] for e in eps if e[2] is not None], [e[0] for e in eps]


def _build_generate_candidates(cfg, folders=None, title_search=None):
    """Resolved, scoped candidates for the generate workflow, narrowed by the page's
    folder and title filters. Uncapped: `generate` sorts and cuts to its own count
    (the old `limit=20` default had one caller, which passed None — B13)."""
    return _narrow_backfill(_resolve_backfill(cfg)['groups'], folders, title_search)


def _backfill_under(group, under):
    """Whether a candidate's files sit at or under `under`, a library-relative folder
    (BACKFILL B15: the dashboard's library map opens Backfill on one title).

    By path, never by title: the map's tiles are folders, and a folder's name
    isn't the arr's title (`Glasshouse` can be Sonarr's `GL4SSHOUSE`, and a
    movie folder carries its year). Every file of a candidate is in one series
    or movie folder, so its representative path answers for all of them.
    """
    path = str(group.get('path') or '').replace('\\', '/')
    under = str(under).replace('\\', '/').strip('/')
    return bool(under) and (path == under or path.startswith(under + '/'))


def _narrow_backfill(groups, folders=None, title_search=None, exclude_keys=None, under=None):
    """The page's folder and title filters, the map's folder scope (B15), and the
    candidates it already grabbed (B6)."""
    if exclude_keys:
        groups = [g for g in groups if g['key'] not in exclude_keys]
    if under:
        groups = [g for g in groups if _backfill_under(g, under)]
    if folders:
        groups = [g for g in groups if g['folder'] in folders]
    if title_search:
        term = title_search.strip().lower()
        groups = [g for g in groups if term in (g.get('arr_title') or '').lower()]
    return groups


def _sort_generate_candidates(groups, sort):
    if sort == 'largest':
        groups.sort(key=lambda g: g.get('total_size') or 0, reverse=True)
    elif sort == 'smallest':
        groups.sort(key=lambda g: g.get('total_size') or 0)
    elif sort == 'random':
        random.SystemRandom().shuffle(groups)
    elif sort == 'alpha':
        groups.sort(key=lambda g: (g.get('arr_title') or '').lower())
    return groups


@app.route('/api/workflows/generate', methods=['POST'])
@require_auth
def workflows_generate():
    data          = request.json or {}
    folders       = data.get('folders') or []
    count         = max(1, min(int(data.get('count', 10) or 10), 500))
    sort          = data.get('sort', 'largest')
    download_from = data.get('download_from') or []
    seeding_on    = data.get('seeding_on') or []
    res_filter    = data.get('res_filter') or []
    source_filter = data.get('source_filter') or []
    hdr_filter    = data.get('hdr_filter') or []
    # B16: "your file or better", each candidate against its own files
    # (`floor_quality`). Anything else is no minimum.
    min_file      = data.get('min_quality') == 'file'
    title_search  = (data.get('title_search') or '').strip()
    under         = (data.get('under') or '').strip() if isinstance(data.get('under'), str) else ''
    # B6 — the keys of candidates whose grab this page's server accepted, held by
    # the page until the audit lands. The run builds its candidates here, so a
    # grabbed candidate the page merely hid would be searched and offered again.
    raw_keys      = data.get('exclude_keys')
    exclude_keys  = ({k for k in raw_keys[:_EXCLUDE_KEYS_MAX] if isinstance(k, str)}
                     if isinstance(raw_keys, list) else set())

    # Checked before the build, which deserializes the media list, so a refused
    # request costs nothing; and again at insert, because the build takes long
    # enough for a second tab to get there first.
    with _gen_jobs_lock:
        _sweep_gen_jobs()
        running = _running_gen_job()
    if running:
        return _gen_job_running_response(running)

    cfg = db_load_config()
    try:
        backfill = _resolve_backfill(cfg)
        narrowed = _narrow_backfill(backfill['groups'], folders=folders or None,
                                    title_search=title_search or None, exclude_keys=exclude_keys,
                                    under=under or None)
        candidates = _sort_generate_candidates(narrowed, sort)[:count]
    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400
    # The errors of the fetch this run's candidates came from (S11). The cache is
    # 120s, so a user who spends longer than that setting filters starts the run
    # against a *re-fetched* library — one that may have lost an instance since
    # the page described it — and this is that fetch's answer, not the page's
    # (B13).
    arr_errors = backfill['arr_errors']

    job_id = secrets.token_hex(8)
    now = time.time()
    job = {'id': job_id, 'status': 'running', 'total': len(candidates),
           'completed': 0, 'stop_flag': False, 'stop_reason': None, 'results': [],
           'started_at': now, 'last_polled': now, 'finished_at': None,
           # Kept on the job so a page that reattaches can still say which
           # instances this run could not read.
           'arr_errors': arr_errors,
           # B17 — what it searched with, how many candidates its filters left
           # before the depth cut, and what kind each searched one is. Set here
           # and never changed: the status poll reads them while the thread runs.
           'filters': _gen_run_filters(under, folders, title_search, min_file, res_filter,
                                       source_filter, hdr_filter, download_from, seeding_on),
           'available': len(narrowed),
           'kinds': {s: sum(1 for c in candidates if c.get('scope') == s)
                     for s in ('season', 'episode', 'movie')}}
    with _gen_jobs_lock:
        running = _running_gen_job()
        if running:
            return _gen_job_running_response(running)
        _gen_jobs[job_id] = job

    def do_generate():
        episode_cache = {}   # (connection, series) -> Sonarr's file->episode join, per job
        for candidate in candidates:
            if not job['stop_flag'] and time.time() - job['last_polled'] > _GEN_ABANDON_SECS:
                # Nobody has asked about this run for ten minutes: the tab that
                # started it is gone. Stop querying indexers for results no one
                # will see (B4). A page that merely navigated away reattaches
                # well inside that window.
                job['stop_flag'] = True
                job['stop_reason'] = 'abandoned'
            if job['stop_flag']:
                job['status'] = 'stopped'
                return
            scope = candidate.get('scope')
            result = {
                'key':               candidate.get('key'),
                'scope':             scope,
                'arr_title':         candidate.get('arr_title', ''),
                'arr_service':       candidate.get('arr_service'),
                'arr_connection_id': candidate.get('arr_connection_id'),
                'arr_id':            candidate.get('arr_id'),
                'arr_url':           candidate.get('arr_url'),
                'path':              candidate.get('rep_path') or candidate.get('path'),
                'season_number':     candidate.get('season_number'),
                'episode_numbers':   candidate.get('episode_numbers') or [],
                'file_count':        candidate.get('file_count', 1),
                'total_size':        candidate.get('total_size', 0),
                'file_quality':      candidate.get('file_quality', ''),
                'file_hdr':          candidate.get('file_hdr', ''),
                'file_ids':          candidate.get('file_ids') or [],
                'season_files_held':     candidate.get('season_files_held'),
                'season_files_unseeded': candidate.get('season_files_unseeded'),
                'search':            candidate.get('search'),
                'status':            'searching',
                'releases':          None,
                'best_release':      None,
                'error':             None,
                # B16. Present from creation and only ever reassigned: the status
                # endpoint serialises this row as `current` while it's searched,
                # and a key appearing mid-iteration raises there.
                'floor_quality':     None,
                'empty':             None,
            }
            job['results'].append(result)
            try:
                search = candidate['search']
                episode_numbers = candidate.get('episode_numbers') or []
                episode_ids = []
                if scope == 'episode':
                    episode_id, episode_numbers, episode_ids = _episode_scope(cfg, candidate, episode_cache)
                    search = _backfill_search(candidate, episode_id=episode_id)
                    result['search'] = search
                    result['episode_numbers'] = episode_numbers
                report = {}
                rows = fetch_release_matrix(
                    cfg, search['service'], search['connection_id'], search['arr_id'],
                    episode_id=search.get('episode_id'),
                    season_number=search.get('season_number'),
                    file_path=search.get('path'),
                    report=report,
                )
                in_scope = [r for r in rows if _release_in_scope(r, scope, episode_numbers,
                                                                 season=candidate.get('season_number'),
                                                                 episode_ids=episode_ids)]
                quality = {'res_filter': res_filter, 'source_filter': source_filter, 'hdr_filter': hdr_filter}
                filtered = _apply_release_filters(in_scope, download_from, seeding_on, **quality)
                floor = (candidate.get('floor_quality') or '') if min_file else ''
                if floor:
                    filtered = [r for r in filtered if not _below_floor(r, floor)]
                result['floor_quality'] = floor or None
                # The arr's own order unless the user asked for closeness to the
                # file on disk (B3, amendment 2). Either way the closeness
                # evidence is attached, so every row still shows what it is
                # against the file you already have.
                filtered = _rank_releases(
                    filtered,
                    'closest' if data.get('release_rank') == 'closest' else 'upgrade',
                    {'total_size':   candidate.get('total_size') or 0,
                     'file_quality': candidate.get('file_quality') or '',
                     'file_hdr':     candidate.get('file_hdr') or ''},
                )
                best = filtered[0] if filtered else None
                result['status']       = 'found' if best else 'not_found'
                result['releases']     = filtered
                result['best_release'] = best
                if not best:
                    result['empty'] = _backfill_empty(report, rows, in_scope, download_from,
                                                      seeding_on, quality, floor)
            except Exception as e:
                log.warning("Generate search failed for %s: %s", candidate.get('arr_title'), e)
                result['status'] = 'error'
                result['error']  = str(e)
            job['completed'] += 1

        job['status'] = 'done'

    def run():
        try:
            do_generate()
        except Exception as e:
            # A run left 'running' would refuse every later run forever.
            log.warning("Generate job %s failed: %s", job_id, e)
            job['status'] = 'error'
        finally:
            job['finished_at'] = time.time()

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'job_id': job_id, 'total': len(candidates), 'arr_errors': arr_errors})


@app.route('/api/workflows/generate/status')
@require_auth
def workflows_generate_status():
    """One run's progress, incrementally (B5).

    `since=n` returns only `results[n:completed]` — the rows that finished since
    the client last read — plus the in-flight row as `current`, without its
    releases. It used to re-send the whole growing result set, every candidate's
    full release list, every two seconds for a run that can last hours.
    Completed rows never change, so there is nothing to reconcile: the client
    appends them and asks again from `next`. Omitting `since` returns everything
    completed so far, which is how a page that navigated away catches up (B4).

    Polling is also what keeps a run alive: `last_polled` is what
    `_GEN_ABANDON_SECS` measures.
    """
    job = _gen_jobs.get(request.args.get('job_id', ''))
    if not job:
        # Swept, or from before a restart. The page forgets the id on this code.
        return jsonify({'status': 'error', 'code': 'job_not_found', 'message': 'Job not found'}), 404
    job['last_polled'] = time.time()
    # Rows below `completed` are final: the job thread bumps the count only after
    # it has finished writing the row.
    completed = job['completed']
    since = max(0, min(request.args.get('since', 0, type=int) or 0, completed))
    current = None
    if job['status'] == 'running' and len(job['results']) > completed:
        current = {k: v for k, v in job['results'][completed].items() if k != 'releases'}
    return jsonify({'status': job['status'], 'total': job['total'], 'completed': completed,
                    'since': since, 'next': completed,
                    'results': job['results'][since:completed],
                    'current': current,
                    'stop_reason': job.get('stop_reason'),
                    'arr_errors': job.get('arr_errors') or [],
                    'filters': job.get('filters'),
                    'available': job.get('available'),
                    'kinds': job.get('kinds')})


@app.route('/api/workflows/generate/stop', methods=['POST'])
@require_auth
def workflows_generate_stop():
    data = request.json or {}
    job  = _gen_jobs.get(data.get('job_id', ''))
    if job and job['status'] == 'running':
        job['stop_flag'] = True
        job['stop_reason'] = 'stopped'
    return jsonify({'status': 'ok'})


_import_watches = {}  # job_id -> {status, message, title, service, source, progress, completed_at}


def _record_backfill_credit(files):
    """Credit a Backfill grab on the Rounds prize layer.

    Counted at the event rather than in `run_audit_process`, for the reason
    `rounds.record_backfill` documents: the next scan sees a library that got a
    little better hardlinked, which is indistinguishable from an arr upgrading
    something on its own, and the media file is replaced on import so the path a
    transition diff would key on frequently does not survive the import.

    Fired when the grab is accepted, **not** when the import watch below
    confirms the file landed. The watch is an in-memory thread that has to live
    through the whole download to award a point for something that already
    happened, and every way it can end early — the container restarting mid
    download, an arr blip, an import that stalls until the user finishes it by
    hand — used to drop the credit with no way to earn it back. `db_update_meta`
    rather than get/set because a scan may be writing the same row.
    """
    try:
        db_update_meta('ns_progress',
                       lambda p: rounds.record_backfill(p, files=files))
    except Exception as e:
        log.warning("Could not record backfill on Rounds progress: %s", e)


def _int_list(value, cap=500):
    """A client-sent id list, reduced to at most `cap` ints. Anything else is dropped."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, int) and not isinstance(v, bool)][:cap]


def _watch_episode_sets(cfg, connection_id, series_id, file_ids):
    """Per library file, the episode ids it holds — `[[id, ...], ...]` — or None if unknown.

    Joined from the library files the candidate was built from, through Sonarr's
    own episode list — `/api/v3/episodefile` carries no episode ids. None when
    there is nothing to join or Sonarr could not be asked, and the watch then
    force-imports nothing: a scope that cannot be established is not a licence
    to import the whole download.

    **Kept per file** since Phase 14 (amendment 1, decision 5 (a)). The watch's
    scope is their union, and a download row naming *some* of one file's
    episodes used to fit it — so a single-episode download was force-imported
    over a two-episode library file, and Sonarr's upgrade recycles the whole
    file (`UpgradeMediaFileService`), leaving the other episode with none.
    """
    if not file_ids:
        return None
    by_file = sonarr_episodes_by_file(cfg, connection_id, series_id)
    if by_file is None:
        return None
    sets = [sorted({ep_id for ep_id, _s, _e in by_file.get(fid, [])}) for fid in file_ids]
    sets = [s for s in sets if s]
    return sets or None


@app.route('/api/workflows/watch_import', methods=['POST'])
@require_auth
def workflows_watch_import():
    data          = request.json or {}
    service       = data.get('service', '')
    connection_id = data.get('connection_id', '')
    arr_id        = data.get('arr_id')
    title         = data.get('title', '') or ''
    # The candidate group's file count — a Sonarr season pack is one grab and N
    # episodes, and Matchmaker counts files. Clamped in `record_backfill`;
    # missing (an older frontend bundle) simply credits one.
    files         = data.get('files', 1)
    # The arr's ids for the library files this backfill is for. Only narrows:
    # a force import is scoped to their episodes (B11), and a Sonarr watch sent
    # none (an older bundle) force-imports nothing rather than everything.
    file_ids      = _int_list(data.get('file_ids'))
    # Which workflow the grab belongs to. Anything but an explicit 'trump' is a
    # Backfill — that is what every bundle that predates the field sends.
    source        = 'trump' if data.get('source') == 'trump' else 'backfill'
    # The grabbed release's info hash, when its indexer supplied one — what the
    # watch tells this download apart from another of the same title by (S07).
    info_hash     = _clean_token(data.get('info_hash'), limit=128)
    if not service or not connection_id or arr_id is None:
        return jsonify({'status': 'error', 'message': 'Missing parameters'}), 400

    # Scored here, at the grab, rather than when the watch confirms the import:
    # the watch is a best-effort helper that nurses the download into the
    # library, and tying the prize to its survival meant a container restart or
    # a stalled import erased credit for work the user had already done. See
    # `_record_backfill_credit`. **Backfill only**: a trump pays on Kingmaker,
    # at execute, and sharing this watch must not pay it out on Matchmaker too —
    # each workflow is paid in its own shape (TR9).
    if source == 'backfill':
        _record_backfill_credit(files)
    return jsonify({'job_id': _start_import_watch(db_load_config(), service, connection_id,
                                                  arr_id, title, file_ids, source,
                                                  info_hash=info_hash)})


def _trump_rescan():
    """TR10 — the audit a trump used to start seconds after its delete.

    That scan recorded the one moment nobody wants recorded: the media file
    still there, its torrent-side link gone, so the hardlink ratio — 70 of the
    100 health points — dipped, and the dip landed in `audit_runs`, the health
    chart and the change log. It runs once the replacement has imported and
    re-hardlinked, which is the state worth measuring.
    """
    if try_start_scanning("trump"):
        threading.Thread(target=run_audit_process, args=("trump",), daemon=True).start()


# A watch's reading of its target's file could not be taken.
_UNREADABLE = object()

# Terminal watch statuses. `done` is the only success, and it needs an
# observation: the arr's file for this target changed (S07). The panel renders
# `error`, `failed` and `unreadable` red, the rest dim. `ready` is a season-pack
# watch's (T25): the download is in the client and the replace waits on the
# user, so the panel keeps it for `_READY_WATCH_TTL` rather than a minute.
WATCH_TERMINAL = frozenset({'done', 'error', 'failed', 'unreadable', 'unobserved',
                            'no_new_file', 'timed_out', 'unconfirmed', 'ready'})
_READY_WATCH_TTL = 3600


def _read_target_files(cfg, service, connection_id, arr_id, episode_ids):
    """The arr's file for a watch's target, or `_UNREADABLE`.

    Radarr: the movie's file id. Sonarr: `[episode_id, file_id]` for each scoped
    episode — never the series' ids, which move whenever Sonarr imports *any*
    episode of it (T11's lesson, one workflow over). A Sonarr watch with no scope
    has no target to read. Through the raising reader, so a failed read is never
    a reading of "no file" (S08's lesson).
    """
    if service == 'sonarr' and not episode_ids:
        return _UNREADABLE
    try:
        return read_arr_file_id(cfg, service, connection_id, arr_id,
                                episode_ids=episode_ids if service == 'sonarr' else None)
    except Exception as e:
        log.info("Import watch: could not read the %s file of item %s (%s)",
                 service, arr_id, type(e).__name__)
        return _UNREADABLE


def _target_landed(service, before, after):
    """Did the target get a new file between two readings? Only if both were read,
    and every part of it — the movie, or each scoped episode — now holds a real
    file with a different id."""
    if before is _UNREADABLE or after is _UNREADABLE:
        return False
    if service == 'radarr':
        return bool(after) and after != before
    old, new = dict(before or []), dict(after or [])
    return bool(old) and all(new.get(ep) and new[ep] != old.get(ep) for ep in old)


def _await_landing(cfg, service, connection_id, arr_id, episode_ids, baseline, reads=3, gap=10):
    """True once the target's file is seen to change; False if it was read and had
    not; None if it could not be told — no baseline, or no reading at all. A few
    reads apart, because an arr drops a queue record as it imports."""
    if baseline is _UNREADABLE:
        return None
    read_any = False
    for i in range(reads):
        current = _read_target_files(cfg, service, connection_id, arr_id, episode_ids)
        if current is not _UNREADABLE:
            read_any = True
            if _target_landed(service, baseline, current):
                return True
        if i < reads - 1:
            time.sleep(gap)
    return False if read_any else None


def _start_import_watch(cfg, service, connection_id, arr_id, title, file_ids, source='backfill',
                        info_hash=None, ignore_ids=()):
    """Follow a grab into the library, on a daemon thread. Returns the job id.

    Shared by Backfill (through `/api/workflows/watch_import`) and Trumped
    (from `execute`, TR9), so both land in `_import_watches` and in the same
    bottom-right import panel every page polls. `file_ids` scopes a Sonarr force
    import to those library files' episodes — the files a backfill is for, or
    the ones a trumped release was imported as; with none, a Sonarr watch
    force-imports nothing (B11).

    **A success needs an observation** (S07, the 2026-09-10 outside review). The
    watch used to turn every empty queue answer into "Imported successfully" —
    an unreadable queue, a failed download, one never seen — and force-imported a
    download still in progress once its two-hour wait ran out. It reaches `done`
    only when the arr's file for this target changed from the reading taken
    before the wait (`_target_landed`); everything else ends in a status of its
    own that is not success (`WATCH_TERMINAL`). Only an `import_pending` outcome
    — the download finished and the arr holding its import — is ever
    force-imported. The download is told apart from another of the same title by
    `info_hash` when the grabbed release carried one, else by Sonarr's episodes,
    else by the movie or series — where two download ids mean a guess, and
    nothing is force-imported. `ignore_ids` are downloads the caller saw in the
    queue before the grab and knows to be something else (TRUMPED TR33): with no
    `info_hash`, one the arr had long refused to import was the only record
    there until the arr noticed the new download, and was force-imported.

    A trump watch that observes its import starts the re-audit (`_trump_rescan`,
    TR10); one that ends any other way nudges the watchdog instead. A Backfill
    watch leaves the scan to the watchdog, as it always has.
    """
    arr_name = 'Sonarr' if service == 'sonarr' else 'Radarr'
    what     = 'trump' if source == 'trump' else 'backfill'
    item     = 'series' if service == 'sonarr' else 'movie'
    job_id = secrets.token_hex(8)
    watch  = {
        'status':       'queued',
        'message':      'Queued — waiting for download client',
        'title':        title,
        'service':      service,
        'source':       source,
        # The sidebar row whose ↓ badge counts this download: the page that
        # started it, as its tab id.
        'workflow':     'trumped' if source == 'trump' else 'backfill',
        # 0.0–1.0 while downloading, from the arr's queue (`queue_progress`);
        # None whenever it is not known. Present from the start so the dict never
        # changes size under a request thread reading it.
        'progress':     None,
        'completed_at': None,
    }
    _import_watches[job_id] = watch

    def do_watch():
        def finish(status, message):
            watch['status']       = status
            watch['message']      = message
            watch['progress']     = None
            watch['completed_at'] = time.time()
            if source != 'trump':
                return
            if status == 'done':
                _trump_rescan()
            else:
                nudge_watchdog(f'a trump import watch that ended {status}')

        def mark_done():
            finish('done', 'Imported successfully')

        try:
            # Joined first, long before the import can land: the join runs from
            # file id to episode, and the import is what replaces those files and
            # retires their ids.
            episode_sets = (_watch_episode_sets(cfg, connection_id, arr_id, file_ids)
                            if service == 'sonarr' else None)
            scope = sorted({e for s in episode_sets for e in s}) if episode_sets else None
            correlate = {'download_id': info_hash, 'episode_ids': None if info_hash else scope,
                         'ignore_ids': ignore_ids}
            # Brief delay so qBit + Sonarr/Radarr have time to register the grab before we poll
            time.sleep(8)
            def on_downloading():
                watch['status']  = 'downloading'
                watch['message'] = 'Downloading — verifying in qBittorrent'

            def on_progress(fraction):
                watch['progress'] = fraction

            # The target's file before the wait: what success is measured against.
            # A baseline that could not be read means this watch can never say done.
            baseline = _read_target_files(cfg, service, connection_id, arr_id, scope)

            res = poll_queue_until_clear(cfg, service, connection_id, arr_id,
                                         on_downloading=on_downloading, on_progress=on_progress,
                                         **correlate)
            if res['outcome'] == 'downloading':
                # The 300 s poll ran out mid-download: wait longer, never force.
                watch['status']  = 'downloading'
                watch['message'] = 'Downloading — waiting for completion'
                res = poll_queue_until_clear(cfg, service, connection_id, arr_id, timeout=7200,
                                             seen=True, on_progress=on_progress, **correlate)

            outcome = res['outcome']
            if outcome == 'no_connection':
                return finish('error', f"The {arr_name} connection this grab was made on is not configured")
            if outcome == 'unreadable':
                return finish('unreadable', f"Could not read {arr_name}'s queue, so auditorr cannot "
                                            f"tell what happened to this grab — check Activity → Queue "
                                            f"in {arr_name}")
            if outcome == 'failed':
                detail = '; '.join(res['messages'])
                return finish('failed', f"The download failed in {arr_name}" + (f": {detail}" if detail else ''))
            if outcome == 'downloading':
                return finish('timed_out', f"Still downloading after two hours — {arr_name} will "
                                           f"import it when it finishes")
            if outcome in ('cleared', 'unobserved'):
                landed = _await_landing(cfg, service, connection_id, arr_id, scope, baseline)
                if landed:
                    return mark_done()
                if outcome == 'unobserved':
                    return finish('unobserved', f"Never appeared in {arr_name}'s queue — check that "
                                                f"the grab reached your download client")
                if landed is None:
                    return finish('unconfirmed', f"Left {arr_name}'s queue, but auditorr could not "
                                                 f"read the {item}'s file to confirm an import — "
                                                 f"check it in {arr_name}")
                return finish('no_new_file', f"Left {arr_name}'s queue without a new file — it may "
                                             f"have been removed or blocklisted in {arr_name}")

            # import_pending: the download is finished and the arr is holding its
            # import. The only outcome that is ever force-imported.
            records = res['records']
            download_ids = {str(r.get('downloadId') or '').upper() for r in records if r.get('downloadId')}
            if not info_hash and len(download_ids) > 1:
                return finish('error', f"More than one download for this {item} is waiting in "
                                       f"{arr_name}'s queue, and auditorr cannot tell which is this "
                                       f"{what}, so nothing was force-imported — finish it from "
                                       f"Activity → Queue in {arr_name}")
            rec             = records[0]
            download_id     = rec.get('downloadId') or ''
            output_path     = rec.get('outputPath') or ''
            download_folder = None
            if output_path:
                download_folder = os.path.dirname(output_path) if '.' in os.path.basename(output_path) else output_path
            if download_id:
                log.info("Manual import will use downloadId %s", download_id)
            elif download_folder:
                log.info("Manual import will use the download's folder")
            else:
                # The arr's library folder used to stand in here, and its listing
                # is the library file itself — a force import from it re-imports
                # the file it is replacing (B11). Say so instead.
                return finish('error', f"{arr_name} did not report where this download is, so "
                                       f"nothing was force-imported — finish it from Activity → "
                                       f"Queue in {arr_name}")
            if service == 'sonarr' and not scope:
                # Unknown episodes are not every episode. A pack forced in whole
                # replaces files other torrents are hardlinked to (B1).
                return finish('error', f"Could not tell which episodes this {what} was for, so "
                                       "nothing was force-imported over your library — finish it "
                                       "from Activity → Queue in Sonarr")

            watch['status']   = 'importing'
            watch['message']  = 'Importing — triggering manual import'
            watch['progress'] = None

            # Fire the command up to 3 times. The command's own status is not
            # trustworthy (Radarr reports `failed` on replacements that succeeded);
            # the arr's file id is, so that is what each attempt is judged by.
            scope_error, after = None, res
            for attempt in range(3):
                try:
                    force_manual_import_by_id(cfg, service, connection_id, arr_id,
                                              download_id=download_id, download_folder=download_folder,
                                              only_episode_ids=scope, whole_episode_sets=episode_sets,
                                              media_folder_fallback=False)
                except ValueError as e:
                    # Typically: nothing in scope is importable any more — the arr
                    # took those episodes itself, and what is left is out of scope.
                    scope_error = str(e)
                after = poll_queue_until_clear(cfg, service, connection_id, arr_id, timeout=60,
                                               seen=True, **correlate)
                if _await_landing(cfg, service, connection_id, arr_id, scope, baseline, reads=1):
                    return mark_done()
                if after['outcome'] != 'import_pending':
                    break
                if attempt < 2:
                    watch['message'] = f'Importing — retrying ({attempt + 2}/3)'
                    time.sleep(20)

            if after['outcome'] == 'cleared':
                landed = _await_landing(cfg, service, connection_id, arr_id, scope, baseline)
                if landed:
                    return mark_done()
                if landed is None:
                    return finish('unconfirmed', f"Left {arr_name}'s queue after the import, but "
                                                 f"auditorr could not read the {item}'s file to "
                                                 f"confirm it — check it in {arr_name}")
                return finish('no_new_file', f"Left {arr_name}'s queue after the import without a "
                                             f"new file — check it in {arr_name}")
            msgs = after.get('messages') or res['messages']
            return finish('error', 'Import stalled: ' + ('; '.join(msgs) or scope_error or 'queue item remained'))
        except Exception as e:
            log.warning("Auto-import failed for %s/%s: %s", service, arr_id, e)
            finish('error', str(e))

    threading.Thread(target=do_watch, daemon=True).start()
    return job_id


def _start_pack_watch(cfg, connection_id, arr_id, season, title, episode_ids, info_hash=None,
                      series_title='', workflow='triage'):
    """Follow a season-pack grab into the client, on a daemon thread (T25). Returns the job id.

    The import watch's queue reading (S07) without its force import. Sonarr
    imports a pack that upgrades every episode on its own, and that's `done`,
    seen the way the import watch sees it: every scoped episode's file changed.
    A pack it holds back (not an upgrade, Sonarr parks it `importBlocked`) ends
    `ready`, with `replace` naming the torrent for T22's dialog. The user
    decides what goes into the library from there, episode by episode.

    The torrent is named by the release's info hash where the indexer gave one,
    else by the one download id Sonarr's queue holds for these episodes. Two
    ids is a guess, and the watch says so rather than naming either. Every key
    exists from creation and is only reassigned, because a request thread
    iterates this dict (`progress`'s rule). `workflow` is the page the grab
    came from, Triage or Backfill, whose sidebar row counts the download.
    """
    job_id = secrets.token_hex(8)
    watch = {
        'status':       'queued',
        'message':      'Queued — waiting for download client',
        'title':        title,
        'service':      'sonarr',
        'source':       'season_pack',
        'workflow':     workflow,
        'progress':     None,
        'completed_at': None,
        # `{hash, instance_id, connection_id, arr_id, season, title}` once the
        # pack is known to be in the client: what the panel's Replace opens.
        'replace':      None,
    }
    _import_watches[job_id] = watch

    def do_watch():
        def finish(status, message, torrent_hash=None):
            if torrent_hash:
                # Lower-cased: Sonarr spells a qBittorrent hash upper-case
                # (`DownloadId = torrent.Hash.ToUpper()`), and both clients list
                # it lower-case.
                watch['replace'] = {'hash': str(torrent_hash).lower(), 'instance_id': None,
                                    'connection_id': connection_id, 'arr_id': arr_id, 'season': season,
                                    'title': series_title}
            watch['status']       = status
            watch['message']      = message
            watch['progress']     = None
            watch['completed_at'] = time.time()

        try:
            correlate = {'download_id': info_hash, 'episode_ids': None if info_hash else episode_ids}
            # Time for the client and Sonarr to register the grab before the first read.
            time.sleep(8)

            def on_downloading():
                watch['status']  = 'downloading'
                watch['message'] = 'Downloading'

            def on_progress(fraction):
                watch['progress'] = fraction

            baseline = _read_target_files(cfg, 'sonarr', connection_id, arr_id, episode_ids)
            res = poll_queue_until_clear(cfg, 'sonarr', connection_id, arr_id,
                                         on_downloading=on_downloading, on_progress=on_progress,
                                         **correlate)
            if res['outcome'] == 'downloading':
                watch['status']  = 'downloading'
                watch['message'] = 'Downloading — waiting for completion'
                res = poll_queue_until_clear(cfg, 'sonarr', connection_id, arr_id, timeout=7200,
                                             seen=True, on_progress=on_progress, **correlate)
            outcome = res['outcome']
            if outcome == 'no_connection':
                return finish('error', 'The Sonarr connection this grab was made on is not configured')
            if outcome == 'unreadable':
                return finish('unreadable', "Could not read Sonarr's queue, so auditorr cannot tell "
                                            "what happened to this grab — check Activity → Queue in Sonarr")
            if outcome == 'failed':
                detail = '; '.join(res['messages'])
                return finish('failed', 'The download failed in Sonarr' + (f': {detail}' if detail else ''))
            if outcome == 'downloading':
                return finish('timed_out', 'Still downloading after two hours. Once it finishes, '
                                           'Triage lists the pack with its Replace action')
            if outcome in ('cleared', 'unobserved'):
                landed = _await_landing(cfg, 'sonarr', connection_id, arr_id, episode_ids, baseline)
                if landed:
                    return finish('done', 'Sonarr imported the pack itself')
                if outcome == 'unobserved':
                    return finish('unobserved', "Never appeared in Sonarr's queue — check that the "
                                                "grab reached your download client")
                return finish('no_new_file', "Left Sonarr's queue without importing it. If the pack "
                                             "is in your client, its episodes can still replace the season's",
                              info_hash)
            # import_pending: finished, and Sonarr is holding the import.
            ids = {str(r.get('downloadId') or '') for r in res['records'] if r.get('downloadId')}
            torrent_hash = info_hash or (next(iter(ids)) if len(ids) == 1 else None)
            if not torrent_hash:
                return finish('error', "Downloaded, but Sonarr's queue holds more than one download "
                                       "for this season, so auditorr can't tell which is the pack. "
                                       "After the next scan Triage lists it with its Replace action")
            return finish('ready', 'Sonarr held the import back', torrent_hash)
        except Exception as e:
            log.warning("Season pack watch failed for sonarr/%s: %s", arr_id, e)
            finish('error', str(e))

    threading.Thread(target=do_watch, daemon=True).start()
    return job_id


@app.route('/api/workflows/watch_import/status')
@require_auth
def workflows_watch_import_status():
    job_id = request.args.get('job_id', '')
    watch  = _import_watches.get(job_id)
    if not watch:
        return jsonify({'status': 'error', 'message': 'Watch not found'}), 404
    return jsonify(watch)


@app.route('/api/workflows/watch_import/active')
@require_auth
def workflows_watch_import_active():
    # Every open auditorr page polls this every five seconds, which makes it the
    # one place Backfill's in-memory jobs are reliably swept (B13).
    _sweep_backfill_jobs()
    now = time.time()
    # Expire jobs completed more than 5 minutes ago, and a season pack waiting
    # on its replace (`ready`, T25) after an hour.
    expired = [k for k, v in list(_import_watches.items()) if v.get('completed_at')
               and now - v['completed_at'] > (_READY_WATCH_TTL if v.get('status') == 'ready' else 300)]
    for k in expired:
        _import_watches.pop(k, None)
    # Return active jobs + jobs completed within the last 60s (so their end states
    # are briefly visible). Keyed on `completed_at`, not on a list of statuses: a
    # watch has more ways to end than done and error since Phase 12 (S07). A
    # `ready` one stays as long as it's kept, because it's waiting on the user.
    jobs = []
    for job_id, watch in list(_import_watches.items()):
        ct = watch.get('completed_at')
        if not ct or now - ct < 60 or watch.get('status') == 'ready':
            jobs.append({'job_id': job_id, **{k: v for k, v in watch.items() if k != 'completed_at'}})
    return jsonify({'jobs': jobs})


@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_frontend(path):
    dist = os.path.join(os.path.dirname(__file__), 'frontend', 'dist')
    if path and os.path.exists(os.path.join(dist, path)):
        return send_from_directory(dist, path)
    return send_from_directory(dist, 'index.html')
