import React, { useState, useEffect, useMemo, useCallback, useRef } from 'react'
import { api } from '../../api'
import { formatBytes } from '../../utils'
import {
  WorkflowPage, WorkflowHeader, EmptyState, WorkflowError, WorkflowWarning, Button,
  Disclosure, Spinner, SpinKeyframes, useAuditComplete, ActionBar, RadioMark,
} from './shared'
import { usePruneSelection } from './ListFilters'
import { DeleteDialog, IgnoredList, PrunedList, usePruneOp } from './PruneDelete'
import { PruneTable, PileTrack, BAR_NOTE, groupWhy, ACCENT, CAPTION, READOUT, CARD, plural, listText } from './PruneTable'
import { RankingCard, PruneFilterBar } from './PruneOptions'
import { useToast } from '../Toast'
import {
  readPrefs, writePrefs, buildGroups, rankOrder, sortGroups, nextSort, searchGroups, searchIgnored,
  readFilter, writeFilter, filterGroups, isFiltered, onWatch, withoutFilters, pickedTrackers,
  classTally, libraryStats, typicalOf, ignoreEntries, ignoredRows, selectionOf,
  leavingTitles, leavingSince, groupLeaving, leavingDiff, isoDay, LEAVING_SIZES, LEAVING_SIZE,
  WINDOWS, dayText,
} from './pruneRules'

// ── Prune (PRUNE, prompts/active/PRUNE.md) ───────────────────────────────────
//
// Library titles that are safest to delete, and the ways off the list: delete
// them (`PruneDelete.jsx`), or ignore them. The server sends facts;
// `pruneRules.js` classifies and ranks, so a weight moved re-ranks at once.
// Every title is a row of one table (`PruneTable.jsx`), under the controls
// (`PruneOptions.jsx`). Nothing is ever selected for the user, and what can be
// deleted is a candidate, or a title only its watch class protects, picked by
// hand (P23).
//
// Opening the page starts a job on the server (Plex, the history source, the
// arrs and the client, read live), and the page polls it. A scan's
// `audit_complete` loads it again, since the job's answer is tied to the scan.

const SHOWN = 100
const NONE = []

const PHASES = {
  start: 'Starting',
  scan: 'Reading the last scan',
  arr: 'Asking Sonarr and Radarr',
  plex: "Reading Plex's library",
  folders: "Reading Plex's show folders",
  plays: 'Reading the watch history',
  plays_plex: "Reading Plex's watch history",
  client: 'Asking the torrent client',
}

// ── Leaving Soon (P21) ───────────────────────────────────────────────────────
//
// The top candidates, as ranked and filtered on screen, in a collection in Plex
// that everyone sees on Home: one per library, since a Plex collection is. A
// card of its own under the ranking (amendment 2, the user's pick from four
// looks): inside the ranking card, its size track read as one more filter on
// the list. One pick, Off or how many, and picking is the whole action: Off
// takes it out of Plex, a size puts that many in. Plex changes only then, or
// on Update, which is offered once the ranking has moved away from what the
// collection holds.

const PROSE = { fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.5 }
const PICKS = [{ value: 0, label: 'Off' }, ...LEAVING_SIZES.map(n => ({ value: n, label: `Top ${n}` }))]

// What it holds, while it's in Plex.
function leavingLines(state, diff, size, today) {
  const cols = Object.values(state?.collections || {})
  const titles = state?.titles || []
  const inPlex = titles.filter(t => t.found !== false).length
  const libs = cols.length > 1 ? ` across ${cols.length} libraries` : ''
  const when = state.updated_at ? `, updated ${dayText(isoDay(state.updated_at.slice(0, 10)), today)}` : ''
  const lines = [`${plural(inPlex, 'title')} in it${libs}${when}.`]
  const moved = [
    diff.left > 0 && `${plural(diff.left, 'title')} in it ${diff.left === 1 ? "isn't" : "aren't"} in the top ${size} now`,
    diff.fresh > 0 && `${plural(diff.fresh, 'title')} in the top ${size} ${diff.fresh === 1 ? "isn't" : "aren't"} in it`,
    diff.gone > 0 && `${plural(diff.gone, 'title')} in it ${diff.gone === 1 ? 'has' : 'have'} left the library`,
  ].filter(Boolean)
  lines.push(moved.length ? `Since then, ${listText(moved)}. Update makes it the top ${size} again.`
    : `It holds the top ${size} as ranked now.`)
  if (diff.missing > 0) lines.push(`Plex couldn't find ${plural(diff.missing, 'title')}, so ${diff.missing === 1 ? "it isn't" : "they aren't"} in the collection.`)
  if (cols.some(c => c.pinned === false)) {
    lines.push("It isn't on Home: Plex didn't pin it, which needs Plex Pass on the server's owner. It's in each library's Collections.")
  }
  return lines
}

function LeaveRadio({ on, onPick, disabled, title, children }) {
  const pick = () => { if (!disabled && !on) onPick() }
  return (
    <div role="radio" aria-checked={on} aria-disabled={disabled || undefined} tabIndex={disabled ? -1 : 0} title={title}
      onClick={pick} onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); pick() } }}
      style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: disabled || on ? 'default' : 'pointer', opacity: disabled && !on ? 0.5 : 1 }}>
      <RadioMark on={on} color={ACCENT} />
      <span style={{ fontSize: 'var(--font-base)', color: 'var(--text)', fontWeight: on ? 600 : 400 }}>{children}</span>
    </div>
  )
}

// `pending` is where a press is taking it while it's on its way: 0 out of
// Plex, else how many. A size needs a candidate to put in (`canUpdate`): one
// picked with none would post an empty list, which takes it out.
function LeavingSoon({ state, diff, size, filtered, today, canUpdate, busy, pending, onPick, onUpdate }) {
  const inPlex = Object.keys(state?.collections || {}).length > 0
  const at = busy ? pending : (inPlex ? size : 0)
  const moved = inPlex && diff.left + diff.fresh + diff.gone > 0
  const lines = inPlex ? leavingLines(state, diff, size, today) : []
  return (
    <div data-prune-leaving-row style={{ ...CARD, padding: '14px 18px', display: 'flex', flexDirection: 'column', gap: 10 }}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        <div style={{ fontSize: 'var(--font-md)', fontWeight: 700, color: 'var(--text)' }}>Leaving Soon in Plex</div>
        <div style={PROSE}>
          A collection of the top candidates, as ranked{filtered ? ' and filtered' : ''} here, on everyone's Plex Home, so the people who watch can see what may go.
        </div>
      </div>
      <div role="radiogroup" aria-label="Leaving Soon in Plex" style={{ display: 'flex', flexWrap: 'wrap', gap: '6px 18px' }}>
        {PICKS.map(o => (
          <LeaveRadio key={o.value} on={at === o.value} onPick={() => onPick(o.value)}
            disabled={busy || (o.value > 0 && !canUpdate)} title={o.value > 0 && !canUpdate ? 'No candidate to put in it' : undefined}>
            {o.label}
          </LeaveRadio>
        ))}
      </div>
      {(lines.length > 0 || busy) && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
          {lines.length > 0 && (
            <div data-prune-leaving style={{ ...CAPTION, display: 'flex', flexDirection: 'column', gap: 2 }}>
              {lines.map(l => <span key={l}>{l}</span>)}
            </div>
          )}
          {busy ? (
            <span style={{ ...CAPTION, display: 'inline-flex', alignItems: 'center', gap: 8 }}>
              <Spinner /> {pending ? (inPlex ? 'Updating Plex…' : `Putting the top ${pending} in Plex…`) : 'Taking it out of Plex…'}
            </span>
          ) : moved && (
            <div><Button size="sm" onClick={onUpdate} disabled={!canUpdate}>Update in Plex</Button></div>
          )}
        </div>
      )}
    </div>
  )
}

// ── The page ─────────────────────────────────────────────────────────────────

const SOURCE_NAME = { tautulli: 'Tautulli', plex: 'Plex' }

export default function Prune({ onNavigate, onTriageGone }) {
  const [data, setData] = useState(null)
  const [job, setJob] = useState(null)
  const [error, setError] = useState(null)
  const [prefs, setPrefsState] = useState(() => readPrefs(window.localStorage))
  const [filter, setFilterState] = useState(() => readFilter(window.sessionStorage))
  const [selected, setSelected] = useState(() => new Set())
  // The table: which titles, in what order, and whether past the first hundred.
  // None of it is stored, and none of it moves a rank or Leaving Soon.
  const [pile, setPile] = useState('candidate')
  const [sort, setSort] = useState({ key: 'rank', flip: false })
  const [q, setQ] = useState('')
  const [whole, setWhole] = useState(false)
  const [details, setDetails] = useState(false)
  const [aside, setAside] = useState({})        // which of Ignored and Deleted are open
  const [busy, setBusy] = useState(false)
  // Leaving Soon: how many go in, picked here (else the last update's), and
  // where a press is taking it while it's on its way (0 out of Plex, else how
  // many), null when nothing is.
  const [leaveSize, setLeaveSize] = useState(null)
  const [leaving, setLeaving] = useState(null)
  // A delete: the titles its dialog was opened on, then the operation, which
  // goes on when the dialog is closed or the page is left.
  const [deleting, setDeleting] = useState(null)
  const [opId, setOpId] = useState(null)
  const [showOp, setShowOp] = useState(false)
  const [op, opLost] = usePruneOp(opId)
  const toast = useToast()
  const timer = useRef(null)
  const alive = useRef(true)

  const setPrefs = useCallback(p => { setPrefsState(p); writePrefs(window.localStorage, p) }, [])
  const setFilter = useCallback(f => { setFilterState(f); writeFilter(window.sessionStorage, f) }, [])

  const load = useCallback(retry => {
    clearTimeout(timer.current)
    setError(null)
    api.pruneReport(retry).then(r => {
      if (!alive.current) return
      if (r.state === 'running') {
        setJob(r)
        timer.current = setTimeout(() => load(false), 1000)
        return
      }
      setJob(null)
      setData(r)
    }).catch(e => {
      if (!alive.current) return
      setJob(null)
      setError(e.message)
    })
  }, [])

  useEffect(() => {
    alive.current = true
    load(false)
    return () => { alive.current = false; clearTimeout(timer.current) }
  }, [load])
  useAuditComplete(useCallback(() => load(false), [load]))

  const allGroups = useMemo(() => (data?.units ? buildGroups(data, prefs, filter) : []), [data, prefs, filter])
  const listed = useMemo(() => allGroups.filter(g => g.pile !== 'ignored'), [allGroups])
  const picked = useMemo(() => pickedTrackers(data, filter), [data, filter])
  // The ranking, over what the filters pass. The search and the sort only
  // choose and order rows of it, so neither moves a rank or Leaving Soon.
  const groups = useMemo(() => rankOrder(filterGroups(listed, filter)), [listed, filter])
  const ranked = useMemo(() => groups.filter(g => g.pile === 'candidate'), [groups])
  const ranks = useMemo(() => new Map(ranked.map((g, i) => [g.key, i + 1])), [ranked])
  const counts = useMemo(() => {
    const n = { candidate: ranked.length, protected: 0, unknown: 0, all: groups.length }
    for (const g of groups) if (g.pile !== 'candidate') n[g.pile] += 1
    return n
  }, [groups, ranked])
  const candidateBytes = useMemo(() => ranked.reduce((s, g) => s + g.freed, 0), [ranked])
  // Both over the whole library: what a filter hides is still in its class, and
  // still what a title is compared with.
  const tally = useMemo(() => classTally(allGroups), [allGroups])
  const lib = useMemo(() => libraryStats(allGroups), [allGroups])
  const today = data?.today
  const ignored = useMemo(() => ignoredRows(data?.ignored, allGroups), [data, allGroups])
  const pruned = useMemo(() => data?.pruned || [], [data])
  const leaveN = leaveSize ?? data?.leaving?.size ?? LEAVING_SIZE
  const leaveDiff = useMemo(() => leavingDiff(data?.leaving, ranked, leaveN, allGroups), [data, ranked, leaveN, allGroups])
  // What each row says about it: when it went in, and whether Update keeps it.
  const leaveRows = useMemo(() => {
    if (!data?.leaving?.titles?.length) return null
    const since = leavingSince(data.leaving)
    const top = new Set(ranked.slice(0, leaveN).map(g => g.key))
    return { since: g => groupLeaving(g, since), keeps: g => top.has(g.key) }
  }, [data, ranked, leaveN])

  const searching = q.trim() !== ''
  const found = useMemo(() => {
    const rows = searching ? searchGroups(groups, q) : pile === 'all' ? groups : groups.filter(g => g.pile === pile)
    return sortGroups(rows, sort)
  }, [groups, q, searching, pile, sort])
  const rows = useMemo(() => (whole ? found : found.slice(0, SHOWN)), [found, whole])
  // A row picked stays on screen: one the list has no place for now is pinned
  // above it, so an action never touches a row nobody can see (#28).
  const pinned = useMemo(() => {
    if (!selected.size) return []
    const on = new Set(rows.map(g => g.key))
    return listed.filter(g => selected.has(g.key) && !on.has(g.key))
  }, [selected, rows, listed])
  const onScreen = useMemo(() => [...pinned, ...rows], [pinned, rows])
  const keys = useMemo(() => [
    ...listed.map(g => g.key),
    ...(aside.ignored ? ignored.map(e => `i:${e.id}`) : []),
    ...(aside.pruned ? pruned.map(r => `d:${r.id}`) : []),
  ], [listed, aside, ignored, pruned])
  usePruneSelection(keys, setSelected)
  const sel = useMemo(() => selectionOf(selected, onScreen, ignored, pruned), [selected, onScreen, ignored, pruned])
  // What a row needs besides its title: one object, so a tick changes no row's.
  const ctx = useMemo(() => ({ prefs, today, picked, lib, windowAt: WINDOWS.indexOf(prefs.window), leavingSize: leaveN }),
    [prefs, today, picked, lib, leaveN])
  const onSort = useCallback(key => setSort(s => nextSort(s, key)), [])
  // One key, or a heading's: all of them on, unless every one already is.
  const toggle = useCallback(ks => setSelected(prev => {
    const next = new Set(prev)
    const off = ks.every(k => prev.has(k))
    for (const k of ks) off ? next.delete(k) : next.add(k)
    return next
  }), [])

  // ── Ignoring, and bringing one back ──
  // The row leaving one list for the other is the answer, so a toast says only
  // what that can't: where the first one went, that a show took every season,
  // and what left Plex's Leaving Soon (amendment 3), which the page can't show.
  // One on every press covered the bar's buttons while the next was picked.
  const ignore = async (body, said) => {
    setBusy(true)
    try {
      const r = await api.pruneIgnore(body)
      setData(d => ({ ...d, ignored: r.ignored, ...('leaving' in r ? { leaving: r.leaving } : null) }))
      setSelected(new Set())
      const out = r.leaving_out ? `${plural(r.leaving_out, 'title')} taken out of Leaving Soon in Plex.` : null
      if (said || out) toast([said, out].filter(Boolean).join(' '), 'success')
      if (r.leaving_note) toast(r.leaving_note, 'warning', 10000)
    } catch (e) {
      toast(e.message, 'error')
    }
    setBusy(false)
  }
  const ignoreTitles = () => ignore({ add: ignoreEntries(sel.titles) }, ignored.length ? null
    : `Ignored ${plural(sel.titles.length, 'title')}. ${sel.titles.length === 1 ? "It's" : "They're"} under Ignored titles, above the table.`)
  const ignoreShows = () => ignore({ add: sel.shows },
    `Ignored ${sel.shows.length === 1 ? `every season of ${sel.shows[0].title}` : plural(sel.shows.length, 'whole show')}.`)
  const stopIgnoring = () => ignore({ remove: sel.ignored.map(e => e.id) })
  const regrab = async () => {
    setBusy(true)
    let asked = 0
    const problems = [], searching = new Set()
    for (const r of sel.pruned) {
      try {
        const got = await api.pruneRegrab(r.id)
        asked += 1
        got.searching.forEach(name => searching.add(name))
        problems.push(...got.problems)
        setData(d => ({ ...d, pruned: got.pruned }))
      } catch (e) {
        problems.push(e.message)
      }
    }
    setBusy(false)
    if (asked) {
      toast(`Searching for ${plural(asked, 'title')} again in ${[...searching].join(' and ')}.`, 'success')
      setSelected(new Set())
    }
    if (problems.length) toast([...new Set(problems)].join(' '), 'error', 10000)
  }

  // ── Leaving Soon ──
  // The list this page was built from goes with it, as a delete's check sends
  // it: one the server no longer holds is read again, and the pick made again.
  const pickLeaving = async n => {
    const clear = !n
    setLeaving(n)
    try {
      const r = await api.pruneLeaving(clear ? { titles: [] }
        : { generated_at: data.generated_at, size: n, titles: leavingTitles(ranked, n) })
      // Only once Plex has it: a pick that failed leaves the radio on what Plex holds.
      if (!clear) setLeaveSize(n)
      setData(d => ({ ...d, leaving: r.leaving }))
      const held = (r.leaving?.titles || []).filter(t => t.found !== false).length
      const said = clear ? 'Leaving Soon is out of Plex.'
        : `Leaving Soon in Plex holds ${plural(held, 'title')}.${r.skipped ? ` ${plural(r.skipped, 'title')} ${r.skipped === 1 ? 'was' : 'were'} left out: ignored, kept, or not placed in Plex since the list was built.` : ''}`
      toast(said, r.leaving?.problems?.length || r.skipped ? 'warning' : 'success')
      if (r.leaving?.problems?.length) toast(r.leaving.problems.join(' '), 'warning', 10000)
    } catch (e) {
      toast(e.code === 'stale' ? "The list changed since it was built, so it's being read again. Pick again once it's back." : e.message,
        e.code === 'stale' ? 'warning' : 'error', 10000)
      if (e.code === 'stale') load(false)
    }
    setLeaving(null)
  }
  const leaveProps = data && {
    state: data.leaving, diff: leaveDiff, size: leaveN, filtered: isFiltered(filter), today: data.today,
    canUpdate: ranked.length > 0 && !!data.watch?.ok, busy: leaving != null, pending: leaving,
    onPick: pickLeaving, onUpdate: () => pickLeaving(leaveN),
  }

  // ── Deleting ──
  // One started elsewhere, or before this page was left and opened again.
  useEffect(() => { if (data?.running) setOpId(id => id || data.running) }, [data])
  const ended = op && op.state !== 'running' ? op : null
  useEffect(() => {
    if (!ended) return
    if (ended.triage_gone?.length) onTriageGone?.(ended.triage_gone)
    setSelected(new Set())
    load(false)
    if (!showOp) {
      const done = ended.titles.filter(t => t.status === 'done').length
      toast(ended.state === 'lost' ? ended.message : `Prune deleted ${done} of ${plural(ended.titles.length, 'title')}.`,
        ended.state !== 'lost' && done === ended.titles.length ? 'success' : 'warning')
      setOpId(null)
    }
  }, [ended?.id])  // eslint-disable-line react-hooks/exhaustive-deps
  // The titles as they're posted, and beside them, never posted, why each one
  // only its class protects is: the dialog says it before the confirm.
  const startDelete = () => setDeleting({
    titles: ignoreEntries(sel.doomed),
    why: Object.fromEntries(sel.byHand.map(g => [JSON.stringify(g.unitIds[0]), groupWhy(g, prefs)])),
  })
  const onDeleting = useCallback(id => { setOpId(id); setShowOp(true); setDeleting(null); setSelected(new Set()) }, [])
  const onStale = useCallback(() => load(false), [load])
  const closeDialog = () => {
    setDeleting(null)
    setShowOp(false)
    if (ended) setOpId(null)
  }
  const most = data?.titles_max || 50

  const header = (
    <WorkflowHeader title="Prune" accent={ACCENT}
      blurb="Library titles that are safest to delete: big, not watched by the people you count, and not earning on the trackers you pick. A title goes with every torrent holding its files, so a pack's seasons go together. Delete the ones you pick, or ignore one to keep it off the table." />
  )

  if (data && !data.enabled) {
    return (
      <WorkflowPage>
        {header}
        <EmptyState icon="info" title="Prune needs Plex"
          sub="Prune reads who watched what from Plex, and from Tautulli when it's set up. Add them in Settings, then run a scan.">
          <Button onClick={() => onNavigate({ tab: 'config', section: 'media_server' })}>Open Settings</Button>
        </EmptyState>
      </WorkflowPage>
    )
  }
  if (data?.unavailable) {
    const why = {
      no_scan: ["Waiting for a scan", "Prune's list comes from a scan made with Plex set up. Run one from the Dashboard, or wait for the next."],
      arr_none: ['No Sonarr or Radarr', 'Prune works on the titles Sonarr and Radarr hold, and neither is set up.'],
      arr_unreachable: ["Couldn't tell which title each file is", "The last scan couldn't ask every Sonarr and Radarr which files they hold. The next scan asks again."],
      error: ["The last scan couldn't build Prune's list", 'The server log says why. The next scan tries again.'],
    }[data.unavailable] || ['Prune is unavailable', String(data.unavailable)]
    return (
      <WorkflowPage>
        {header}
        <EmptyState icon="info" title={why[0]} sub={why[1]} />
      </WorkflowPage>
    )
  }

  const w = data?.watch
  // Where the plays come from and who's counted, then the rest, folded.
  const statusBits = [], detailBits = []
  if (w?.ok) {
    // Merged (P15): Tautulli's plays, and the views only Plex's history has.
    const merged = (w.sources || []).length > 1
    statusBits.push(`Plays from ${(w.sources || [w.source]).map(s => SOURCE_NAME[s] || s).join(' and ')}`)
    statusBits.push(w.viewers === 'all' ? "everyone's counted" : `${plural(w.viewers, 'viewer')} counted`)
    if (w.movies_placed != null) detailBits.push(`${plural(w.movies_placed, 'movie')} and ${plural(w.shows_placed, 'show')} found in Plex`)
    detailBits.push(`${plural(w.joined, 'play')} matched to a title${merged && w.joined_plex ? `, ${w.joined_plex.toLocaleString()} only in Plex's history` : ''}`)
    if (w.unjoined) detailBits.push(`${plural(w.unjoined, 'play')} of things Plex no longer lists`)
    if (w.plex_unmatched) detailBits.push(`${plural(w.plex_unmatched, 'play')} in Plex's history counted though their account couldn't be matched to one of Tautulli's`)
    if (!merged) detailBits.push('finished plays only (Tautulli adds how far each got)')
  }
  if (data?.uploads?.first_day) detailBits.push(`upload measured since ${dayText(isoDay(data.uploads.first_day), today)}`)
  const filtered = isFiltered(filter)
  const unknownHidden = onWatch(filter) ? listed.filter(g => g.pile === 'unknown').length : 0
  // What a search found where the table can't show it.
  const behind = searching && filtered ? searchGroups(listed, q).length - found.length : 0
  const inIgnored = searching ? searchIgnored(ignored, q).length : 0
  const foundLine = searching && (
    <div data-prune-found style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: '4px 12px' }}>
      <span style={CAPTION}>
        {plural(found.length, 'title')} found, looking in every pile.
        {behind > 0 && ` ${plural(behind, 'more is', 'more are')} hidden by the filters.`}
        {inIgnored > 0 && ` ${inIgnored.toLocaleString()} in Ignored titles.`}
      </span>
      {behind > 0 && <Button size="sm" variant="ghost" onClick={() => setFilter(withoutFilters(filter))}>Clear filters</Button>}
      {inIgnored > 0 && !aside.ignored && (
        <Button size="sm" variant="ghost" onClick={() => setAside(a => ({ ...a, ignored: true }))}>Show ignored titles</Button>
      )}
    </div>
  )
  const nothing = searching ? 'No title matches.'
    : pile === 'candidate' ? 'No title is a candidate. What’s protected says why.'
    : pile === 'unknown' ? 'Plex could place every title.' : 'No title is protected.'
  const tooMany = sel.doomed.length > most
  const running = !!opId && !ended
  const summary = [
    sel.titles.length > 0 && `${plural(sel.titles.length, 'title')} selected`,
    sel.doomed.length > 0 && `up to ${formatBytes(sel.freed)} freed`,
    sel.byHand.length > 0 && `${sel.byHand.length === sel.doomed.length ? (sel.byHand.length === 1 ? "it's" : "they're") : `${sel.byHand.length} ${sel.byHand.length === 1 ? 'is' : 'are'}`} protected by watch class`,
    sel.blocked > 0 && `${sel.blocked === sel.titles.length ? (sel.blocked === 1 ? "it can't" : "none can") : `${sel.blocked} can't`} be deleted, only ignored`,
    tooMany && `${most} at most can be deleted at a time`,
    !tooMany && running && sel.doomed.length > 0 && 'a delete is already running',
    sel.ignored.length > 0 && `${plural(sel.ignored.length, 'ignored title')} selected`,
    sel.pruned.length > 0 && `${plural(sel.pruned.length, 'deleted title')} selected`,
  ].filter(Boolean).join(' · ')

  return (
    <WorkflowPage>
      {header}
      <WorkflowError message={error} />
      {error && <div><Button size="sm" onClick={() => load(true)}>Try again</Button></div>}

      {job && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, ...CAPTION }}>
          <Spinner />
          <span>{PHASES[job.phase] || 'Working'}</span>
          {job.done != null && (
            <span style={READOUT}>{job.total != null ? `${job.done.toLocaleString()} of ${job.total.toLocaleString()}` : job.done.toLocaleString()}</span>
          )}
        </div>
      )}

      {running && !showOp && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, ...CAPTION }}>
          <Spinner />
          <span>Deleting titles</span>
          {op && <span style={READOUT}>{op.done} of {op.total}</span>}
          <Button size="sm" onClick={() => setShowOp(true)}>Show progress</Button>
        </div>
      )}

      {data && (
        <>
          {(statusBits.length > 0 || detailBits.length > 0) && (
            <div data-prune-status style={{ ...CAPTION, display: 'flex', flexDirection: 'column', gap: 4 }}>
              <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: '2px 12px' }}>
                {statusBits.length > 0 && <span>{statusBits.join(' · ')}</span>}
                {detailBits.length > 0 && <Disclosure open={details} onClick={() => setDetails(d => !d)}>Details</Disclosure>}
              </div>
              {details && <span>{detailBits.join(' · ')}</span>}
            </div>
          )}
          {w && !w.ok && (
            <WorkflowWarning>
              Couldn't read the watch history: {w.message}. Every title reads Unknown until it can, and an unknown title is never a candidate.
            </WorkflowWarning>
          )}
          {w?.shows_no_folder > 0 && (
            <WorkflowWarning>
              Plex gave no folder for {plural(w.shows_no_folder, 'show')}, so {w.shows_no_folder === 1 ? 'its series' : 'their series'} can't be found and {w.shows_no_folder === 1 ? 'reads' : 'read'} Unknown.
            </WorkflowWarning>
          )}
          {w?.picks_ignored > 0 && (
            <WorkflowWarning>
              {plural(w.picks_ignored, 'viewer')} picked in Settings {w.picks_ignored === 1 ? 'is a' : 'are'} {w.source === 'tautulli' ? 'Plex' : 'Tautulli'} {w.picks_ignored === 1 ? 'account' : 'accounts'}, and the accounts are {w.source === 'tautulli' ? "Tautulli's while it's set up" : "Plex's without Tautulli"}. Pick again in Settings. Until then, everyone's plays count.
            </WorkflowWarning>
          )}
          {data.torrents && !data.torrents.ok && (
            <WorkflowWarning>
              {data.torrents.message}. Every title with a torrent is protected until the client answers, since its seed-time minimums can't be checked.
            </WorkflowWarning>
          )}
          {data.arr && !data.arr.ok && (
            <WorkflowWarning>
              {data.arr.failed.join(', ')} didn't list its titles, so its titles show by id.
            </WorkflowWarning>
          )}

          <RankingCard prefs={prefs} setPrefs={setPrefs} filter={filter} setFilter={setFilter}
            tally={tally} data={data} picked={picked} onNavigate={onNavigate} />
          <LeavingSoon {...leaveProps} />

          {(ignored.length > 0 || pruned.length > 0) && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: '6px 22px' }}>
                {ignored.length > 0 && (
                  <Disclosure open={!!aside.ignored} onClick={() => setAside(a => ({ ...a, ignored: !a.ignored }))}>
                    Ignored titles <span style={READOUT}>{ignored.length.toLocaleString()}</span>
                  </Disclosure>
                )}
                {pruned.length > 0 && (
                  <Disclosure open={!!aside.pruned} onClick={() => setAside(a => ({ ...a, pruned: !a.pruned }))}>
                    Deleted titles <span style={READOUT}>{pruned.length.toLocaleString()}</span>
                  </Disclosure>
                )}
              </div>
              {aside.ignored && ignored.length > 0 && (
                <>
                  <span style={CAPTION}>Ignored titles stay off the table in every ranking and can't be deleted from here. Select one to stop ignoring it.</span>
                  <IgnoredList rows={ignored} selected={selected} onToggle={toggle} today={today} />
                </>
              )}
              {aside.pruned && pruned.length > 0 && (
                <>
                  <span style={CAPTION}>What Prune deleted, newest first. Select one to re-grab it: Sonarr or Radarr monitors it again and searches for it, by its own quality profile.</span>
                  <PrunedList rows={pruned} selected={selected} onToggle={toggle} today={today} client={data.client} />
                </>
              )}
            </div>
          )}

          {!listed.length ? (allGroups.length > 0 ? (
            <EmptyState title="Nothing left to list" sub="Every title in the library is ignored." />
          ) : (
            <EmptyState title="Nothing to list" sub="No title Sonarr or Radarr holds was found in the last scan." />
          )) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
              <PruneFilterBar filter={filter} setFilter={setFilter} q={q} setQ={setQ} perFile={prefs.sizeBy === 'file'}
                filtered={filtered} shown={groups.length} total={listed.length} unknownHidden={unknownHidden} found={foundLine} />
              <PileTrack value={pile} onChange={setPile} counts={counts} freed={candidateBytes} searching={searching} />
              <PruneTable rows={rows} pinned={pinned} ranks={ranks} sort={sort} onSort={onSort} selected={selected} onToggle={toggle}
                ctx={ctx} leaving={leaveRows} empty={!groups.length && !searching ? 'No title passes the filters.' : nothing} />
              <div style={{ display: 'flex', alignItems: 'baseline', flexWrap: 'wrap', gap: '4px 20px' }}>
                {found.length > rows.length && (
                  <Disclosure open={false} onClick={() => setWhole(true)}>Show all {found.length.toLocaleString()}</Disclosure>
                )}
                {typicalOf(lib) && <span style={{ ...CAPTION, flex: '1 1 300px' }}>{BAR_NOTE}</span>}
              </div>
            </div>
          )}

          {summary && (
            <ActionBar summary={summary}>
              {sel.ignored.length > 0 && <Button onClick={stopIgnoring} disabled={busy}>Stop ignoring ({sel.ignored.length})</Button>}
              {sel.pruned.length > 0 && <Button onClick={regrab} disabled={busy}>Re-grab ({sel.pruned.length})</Button>}
              {sel.shows.length > 0 && (
                <Button onClick={ignoreShows} disabled={busy} title="Every season, and any added later">
                  {sel.shows.length === 1 ? 'Ignore whole show' : `Ignore ${sel.shows.length} whole shows`}
                </Button>
              )}
              {sel.titles.length > 0 && <Button onClick={ignoreTitles} disabled={busy}>Ignore ({sel.titles.length})</Button>}
              {sel.doomed.length > 0 && (
                <Button variant="danger" disabled={busy || tooMany || running}
                  onClick={startDelete}>
                  Delete {plural(sel.doomed.length, 'title')}…
                </Button>
              )}
            </ActionBar>
          )}
        </>
      )}
      {(deleting || (opId && showOp)) && (
        <DeleteDialog titles={deleting?.titles || NONE} why={deleting?.why} list={data} listError={error} lastSeeders={prefs.lastSeeders}
          client={data?.client || 'the client'}
          opId={deleting ? null : opId} op={op} lost={opLost}
          onDeleting={onDeleting} onStale={onStale} onClose={closeDialog} onNavigate={onNavigate} />
      )}
      <SpinKeyframes />
    </WorkflowPage>
  )
}
