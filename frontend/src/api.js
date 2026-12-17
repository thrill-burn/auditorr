// Read secret from localStorage (set on first load if AUDITORR_SECRET env is needed)
function getSecret() {
  return localStorage.getItem('auditorr_secret') || ''
}

async function req(path, opts = {}, retried = false) {
  const secret = getSecret()
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) }
  if (secret) headers['X-Auditorr-Secret'] = secret

  const res = await fetch('/api' + path, { ...opts, headers })

  if (res.status === 401) {
    if (retried) throw new Error('Authentication required')
    // Prompt for secret if auth fails
    const s = window.prompt('auditorr requires an access key. Enter AUDITORR_SECRET:')
    if (s) {
      localStorage.setItem('auditorr_secret', s)
      return req(path, opts, true)
    }
    throw new Error('Authentication required')
  }

  const data = await res.json()
  if (!res.ok) {
    const err = new Error(data.message || data.error || 'Request failed')
    err.code = data.code
    err.data = data
    throw err
  }
  return data
}

// A plain-text body (a generated script) plus its response headers. The body
// stays plain so copy and download hand over exactly the script; what a page
// needs to know about it — when Cleanup's selection was checked against the
// torrent client, how many files that dropped — rides the headers instead.
async function reqText(path, opts = {}, retried = false) {
  const secret = getSecret()
  const headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) }
  if (secret) headers['X-Auditorr-Secret'] = secret

  const res = await fetch('/api' + path, { ...opts, headers })

  if (res.status === 401) {
    if (retried) throw new Error('Authentication required')
    const s = window.prompt('auditorr requires an access key. Enter AUDITORR_SECRET:')
    if (s) {
      localStorage.setItem('auditorr_secret', s)
      return reqText(path, opts, true)
    }
    throw new Error('Authentication required')
  }

  if (!res.ok) {
    const data = await res.json().catch(() => ({}))
    const err = new Error(data.message || data.error || 'Request failed')
    err.code = data.code
    err.data = data
    throw err
  }
  return { text: await res.text(), headers: res.headers }
}

// A render error the error boundary caught, sent to the server log. Not `req`:
// a 401 there opens a key prompt, which is the wrong thing to show over a crash
// screen. Resolves true when the server logged it and false otherwise, and
// never throws.
export async function reportClientError(body) {
  try {
    const secret = getSecret()
    const headers = { 'Content-Type': 'application/json' }
    if (secret) headers['X-Auditorr-Secret'] = secret
    const res = await fetch('/api/debug/client_error', { method: 'POST', headers, body: JSON.stringify(body) })
    return res.ok
  } catch (_) {
    return false
  }
}

// Decoration the library map asks for on hover (a title's arr detail and its
// poster): never throws, and a 401 never opens the key prompt, which a hover
// mustn't. The poster comes back as a blob, not an <img src>, because an image
// request can't carry the access key. Null on any failure.
async function reqQuiet(path, as = 'json') {
  try {
    const secret = getSecret()
    const res = await fetch('/api' + path, { headers: secret ? { 'X-Auditorr-Secret': secret } : {} })
    if (!res.ok) return null
    if (as === 'image') {
      return (res.headers.get('content-type') || '').startsWith('image/') ? await res.blob() : null
    }
    return await res.json()
  } catch (_) {
    return null
  }
}

export const api = {
  results:        ()     => req('/results'),
  nextSteps:      ()     => req('/next_steps'),
  files:          (tab)  => req('/files?tab=' + tab),
  progress:       ()     => req('/progress'),
  changes:        ()     => req('/changes'),
  changeLog:      ()     => req('/change_log'),
  auditHistory:   ()     => req('/audit_history'),
  clearHistory:   ()     => req('/clear_history', { method: 'POST' }),
  startScan:      ()     => req('/start_scan', { method: 'POST' }),
  getConfig:      ()     => req('/config'),
  saveConfig:     (conf) => req('/config', { method: 'POST', body: JSON.stringify(conf) }),
  testConnection: (conf) => req('/test_connection', { method: 'POST', body: JSON.stringify(conf) }),
  testPaths:      (conf) => req('/test_paths',      { method: 'POST', body: JSON.stringify(conf) }),
  testSonarr: (url, apiKey) => req('/test_sonarr', { method: 'POST', body: JSON.stringify({ url, api_key: apiKey }) }),
  testRadarr: (url, apiKey) => req('/test_radarr', { method: 'POST', body: JSON.stringify({ url, api_key: apiKey }) }),
  testArrConnections: (conf) => req('/test_arr_connections', { method: 'POST', body: JSON.stringify(conf) }),
  actionScript: (type, body) => body
    ? reqText('/actions/script/' + type, { method: 'POST', body: JSON.stringify(body) })
    : reqText('/actions/script/' + type),
  sonarrRescan: (paths)   => req('/actions/sonarr_rescan', { method: 'POST', body: JSON.stringify({ paths }) }),
  radarrRescan: (paths)   => req('/actions/radarr_rescan', { method: 'POST', body: JSON.stringify({ paths }) }),
  forceImport: (items)    => req('/workflows/force_import', { method: 'POST', body: JSON.stringify({ items }) }),
  sonarrSearch: (path)    => req('/actions/sonarr_search', { method: 'POST', body: JSON.stringify({ path }) }),
  radarrSearch: (path)    => req('/actions/radarr_search', { method: 'POST', body: JSON.stringify({ path }) }),
  uploadStats: (params) => {
    if (params && typeof params === 'object') {
      const q = new URLSearchParams()
      if (params.from) q.set('from', params.from)
      if (params.to)   q.set('to',   params.to)
      return req('/upload_stats?' + q.toString())
    }
    return req('/upload_stats?days=' + params)
  },
  uploadSnapshotCounts: ()               => req('/upload_snapshots/source_counts'),
  retagUploadSnapshots:  (from, to, source) => req('/upload_snapshots/retag',  { method: 'POST', body: JSON.stringify({ from, to: to || undefined, source }) }),
  deleteUploadSnapshots: (from, to)         => req('/upload_snapshots/delete', { method: 'POST', body: JSON.stringify({ from, to: to || undefined }) }),
  libraryMap: ()          => req('/library_map'),
  exclusionSuggestions: () => req('/exclusion_suggestions'),
  libraryMapTitle:  (folder) => reqQuiet('/library_map/title?folder=' + encodeURIComponent(folder)),
  libraryMapPoster: (folder) => reqQuiet('/library_map/poster?folder=' + encodeURIComponent(folder), 'image'),
  acquireCandidates: ()   => req('/workflows/acquire_candidates'),
  acquireReleases: (params) => req('/workflows/acquire_releases?' + new URLSearchParams(params)),
  saveAcquirePrefs: (prefs) => req('/workflows/acquire_prefs', { method: 'POST', body: JSON.stringify(prefs) }),
  grabRelease:        (params) => req('/workflows/grab_release',      { method: 'POST', body: JSON.stringify(params) }),
  watchImport:        (params) => req('/workflows/watch_import',      { method: 'POST', body: JSON.stringify(params) }),
  watchImportStatus:  (jobId)  => req('/workflows/watch_import/status?job_id=' + jobId),
  watchImportActive:  ()       => req('/workflows/watch_import/active'),
  importCheck:        (items)  => req('/workflows/import_check',        { method: 'POST', body: JSON.stringify({ items }) }),
  startGenerate:  (params) => req('/workflows/generate',        { method: 'POST', body: JSON.stringify(params) }),
  generateStatus: (jobId, since) => req('/workflows/generate/status?job_id=' + jobId + (since != null ? '&since=' + since : '')),
  stopGenerate:   (jobId)  => req('/workflows/generate/stop',   { method: 'POST', body: JSON.stringify({ job_id: jobId }) }),
  workflowIndexers: ()   => req('/workflows/indexers'),
  triageReport:   ()         => req('/workflows/triage'),
  triageVerify:   (items)    => req('/workflows/triage/verify', { method: 'POST', body: JSON.stringify({ items }) }),
  triageQueue:    ()         => req('/workflows/triage/queue'),
  cleanupReport:  ()         => req('/workflows/cleanup'),
  dedupeReport:   ()         => req('/workflows/dedupe'),
  // Prune (PRUNE): a job builds the answer; poll until `state` isn't 'running'.
  pruneReport:    (retry)    => req('/workflows/prune' + (retry ? '?retry=1' : '')),
  // What's ignored, the check before a delete, the delete (both are operations to
  // poll), and bringing a deleted title back (PRUNE P18–P20).
  pruneIgnore:    (body)     => req('/workflows/prune/ignore', { method: 'POST', body: JSON.stringify(body) }),
  prunePlan:      (body)     => req('/workflows/prune/plan', { method: 'POST', body: JSON.stringify(body) }),
  pruneExecute:   (body)     => req('/workflows/prune/execute', { method: 'POST', body: JSON.stringify(body) }),
  pruneOp:        (id)       => req(`/workflows/prune/op/${encodeURIComponent(id)}/status`),
  pruneOpStop:    (id)       => req(`/workflows/prune/op/${encodeURIComponent(id)}/stop`, { method: 'POST' }),
  pruneRegrab:    (id)       => req('/workflows/prune/regrab', { method: 'POST', body: JSON.stringify({ id }) }),
  pruneLeaving:   (body)     => req('/workflows/prune/leaving', { method: 'POST', body: JSON.stringify(body) }),
  pruneTest:      (body)     => req('/workflows/prune/test', { method: 'POST', body: JSON.stringify(body) }),
  pruneAccounts:  (body)     => req('/workflows/prune/accounts', { method: 'POST', body: JSON.stringify(body) }),
  excludePatterns: (patterns) => req('/workflows/exclude', { method: 'POST', body: JSON.stringify({ patterns }) }),
  removeTorrents: (items, deleteFiles = 'auto', plan) => req('/workflows/remove_torrents', { method: 'POST', body: JSON.stringify({ items, delete_files: deleteFiles, ...(plan ? { plan } : {}) }) }),
  triageResolveGroups: (hashes) => req('/workflows/triage/resolve_groups', { method: 'POST', body: JSON.stringify({ hashes }) }),
  triageReplacePlan: (params) => req('/workflows/triage/replace_plan', { method: 'POST', body: JSON.stringify(params) }),
  triageReplace:     (params) => req('/workflows/triage/replace',      { method: 'POST', body: JSON.stringify(params) }),
  // T25 — Find the season pack: the client first, then Sonarr's search, then the grab.
  seasonPackLookup:   (params) => req('/workflows/season_pack/lookup',   { method: 'POST', body: JSON.stringify(params) }),
  seasonPackReleases: (params) => req('/workflows/season_pack/releases', { method: 'POST', body: JSON.stringify(params) }),
  seasonPackGrab:     (params) => req('/workflows/season_pack/grab',     { method: 'POST', body: JSON.stringify(params) }),
  trumpParse:        (pmText)  => req('/workflows/trump/parse',          { method: 'POST', body: JSON.stringify({ pm_text: pmText }) }),
  trumpResolveGroup: (oldTitles, seedHashes, indexer, newTitle) => req('/workflows/trump/resolve_group', { method: 'POST', body: JSON.stringify({ old_titles: oldTitles, seed_hashes: seedHashes, indexer, new_title: newTitle }) }),
  trumpSearchRelease: (params) => req('/workflows/trump/search_release', { method: 'POST', body: JSON.stringify(params) }),
  trumpExecute:      (params)  => req('/workflows/trump/execute',        { method: 'POST', body: JSON.stringify(params) }),
  browseData:    ()       => req('/browse_data'),
  sourceInfo:    ()       => req('/source_info'),
  fetchSavePath: (creds)  => req('/source_save_path', { method: 'POST', body: JSON.stringify(creds) }),
}
