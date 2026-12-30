// What the sidebar's Triage and Cleanup badges say between scans, what Cleanup's
// own boxes add up to, and when a scan has ended.
// No React here, so `backend_tests/test_count_rules.py` runs it under node.
//
// The counts are the last audit's, and the pages are ahead of it: Triage's
// verification drops a torrent the client no longer holds, and an action drops
// its own rows. The badge used to wait for the next audit, which waits for the
// workflow pages to go quiet, so it said 1 over an empty page for minutes.
// `gone` is the rows that have left a page since that audit, as a Map of row
// key → was it a dead seed (Triage's; false for a Cleanup row).
// Keyed, not counted: verification finds the same row gone on every visit.

export const NONE_GONE = new Map()

// How many rows the Triage page will list, per torrent. The sidebar badge and
// the Cleanup page's cross-link both show this, and they must agree with the
// page. `triage_counts` is computed by the audit (audit.count_triage_items),
// one per row, which is what lets a dropped row be taken off it. The fallback
// is the old per-file sum, for results written before that count: it isn't in
// rows, so nothing is taken off it.
export function triageRowCount(details, gone = NONE_GONE) {
  if (!details) return 0
  if (details.triage_counts) return Math.max(0, details.triage_counts.total - gone.size)
  return (details.not_imported_count || 0) + (details.dead_seed_count || 0)
}

// Triage's dead seeds, per torrent: the rows a missed trump PM ends up as.
export function deadSeedCount(details, gone = NONE_GONE) {
  if (!details) return 0
  if (!details.triage_counts) return details.dead_seed_count || 0
  const dead = [...gone.values()].filter(Boolean).length
  return Math.max(0, (details.triage_counts.dead_seeds || 0) - dead)
}

// How many rows the Cleanup page will list: orphans, plus leftover links to a
// live torrent's files (CLEANUP C17). The sidebar badge and Triage's cross-link
// both show it. `leftover_count` is absent from details written before it, which
// is zero leftovers, as those scans found none.
export function cleanupRowCount(details, gone = NONE_GONE) {
  if (!details) return 0
  return Math.max(0, (details.orphaned_torrent_count || 0) + (details.leftover_count || 0) - gone.size)
}

// Cleanup's boxes, from the rows the page still has. The report's own totals
// are the last audit's, so excluding rows left "Total: 40 files" over an empty
// list. The same sums as `workflows_cleanup`, which the test holds them to.
export function cleanupTotals(groups) {
  const sum = () => ({ count: 0, size: 0 })
  const t = { file_count: 0, path_count: 0, total_size: 0, keeps_copy: sum(), only_copy: sum(), unverified: sum() }
  for (const g of groups) {
    for (const f of g.files) {
      t.file_count++
      t.path_count += f.paths.length
      t.total_size += f.size
      const pile = f.state === 'last_copy' ? t.only_copy : f.state === 'unverified' ? t.unverified : t.keeps_copy
      pile.count++
      pile.size += f.size
    }
  }
  return t   // the most a delete could free is only_copy.size
}

// `gone` with these [key, wasDeadSeed] rows added; the same Map when they were
// all known, so the app doesn't draw again for nothing.
export function withGone(gone, rows) {
  if (rows.every(([key]) => gone.has(key))) return gone
  return new Map([...gone, ...rows])
}

// Whether a scan ended since the last progress poll. `prev` is that poll's
// `{ scanning, completedAt }`; completedAt is null before the first one.
//
// Seeing `is_scanning` go false isn't enough. The poll is every 5 seconds (and
// far slower in a background tab), a small library scans in 2 or 3, and a scan
// no poll landed inside went unnoticed: the badge, the Dashboard and every open
// page kept the scan before it. The server's completion time gives that one
// away. It is 0 after a restart, which isn't a scan ending.
export function scanEnded(prev, state) {
  if (state.is_scanning) return false
  if (prev.scanning) return true
  const at = state.last_scan_completed_at
  return prev.completedAt != null && !!at && at !== prev.completedAt
}
