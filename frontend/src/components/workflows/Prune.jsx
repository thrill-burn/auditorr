import React, { useState, useEffect, useMemo, useCallback, useRef } from 'react'
import { api } from '../../api'
import { formatBytes } from '../../utils'
import {
  WorkflowPage, WorkflowHeader, EmptyState, WorkflowError, WorkflowWarning, Segmented, Button,
  StatBox, Dot, ITEM_TITLE, SectionHeading, Disclosure, Spinner, SpinKeyframes, useAuditComplete, tint,
} from './shared'
import {
  readPrefs, writePrefs, withPreset, withWeight, buildGroups, rankCandidates, goalCut,
  readFilter, writeFilter, filterGroups, pickedTrackers, uploadSince, uploadEstimatedBefore,
  PRESETS, WEIGHT_KEYS, WINDOWS, THRESHOLDS, CLASSES, GATES, agoText, dayText,
} from './pruneRules'

// ── Prune (PRUNE, prompts/active/PRUNE.md) ───────────────────────────────────
//
// Library titles that are safest to delete. Phase 2 is this page, read only:
// the user checks the ranking against what they know before anything can
// delete (phase 3). The server sends facts; `pruneRules.js` classifies and
// ranks, so a weight moved re-ranks at once.
//
// Opening the page starts a job on the server (Plex, the history source, the
// arrs and the client, read live), and the page polls it. A scan's
// `audit_complete` loads it again, since the job's answer is tied to the scan.

const ACCENT = 'var(--cyan)'
const PILE_COLOR = { candidate: ACCENT, protected: 'var(--green)', unknown: 'var(--text-dim)' }
const SHOWN = 40

const PHASES = {
  start: 'Starting',
  scan: 'Reading the last scan',
  arr: 'Asking Sonarr and Radarr',
  plex: "Reading Plex's library",
  folders: "Reading Plex's show folders",
  plays: 'Reading the watch history',
  client: 'Asking the torrent client',
}

const WEIGHT_LABELS = { size: 'Size', watch: 'Watch history', yield: 'Upload', age: 'Age' }
const WEIGHT_OPTIONS = [
  { value: 0, label: 'Off' }, { value: 1, label: 'Low' }, { value: 2, label: 'Normal' }, { value: 3, label: 'High' },
]
const THRESHOLD_LABELS = {
  newDays:         ['New for', 'days', 'A title nobody has played stays protected this long after it was added.'],
  recentDays:      ['Recent play', 'days', 'A play this recent keeps the next season protected (Up next).'],
  doneMonths:      ['Done after', 'months', 'A finished title becomes a candidate once nobody has played it for this long.'],
  abandonedMonths: ['Abandoned after', 'months', 'A title started and not finished becomes a candidate after this long.'],
  regularGapDays:  ['Regular across', 'days', 'Plays spread over at least this many days mark a title watched regularly.'],
  regularMonths:   ['Regular within', 'months', '…as long as the last of them was this recent.'],
  lastSeeders:     ['Protect at seeders', '≤', 'A torrent with this many seeders or fewer, counting you, keeps its title. 0 turns it off.'],
}

const plural = (n, word, many) => `${n.toLocaleString()} ${n === 1 ? word : (many || `${word}s`)}`

// ── Small pieces ─────────────────────────────────────────────────────────────

const ROW_LABEL = { fontSize: 'var(--font-base)', fontWeight: 600, color: 'var(--text)', minWidth: 120 }
const CAPTION = { fontSize: 'var(--font-sm)', color: 'var(--text-dim)', lineHeight: 1.5 }
const READOUT = { fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }

function NumberInput({ value, onChange, min, max, width = 72, ariaLabel }) {
  const [focused, setFocused] = useState(false)
  const [text, setText] = useState(String(value ?? ''))
  useEffect(() => { if (!focused) setText(String(value ?? '')) }, [value, focused])
  const commit = raw => {
    const n = Number(raw)
    if (raw !== '' && Number.isFinite(n) && n >= min && n <= max) onChange(n)
  }
  return (
    <input type="number" min={min} max={max} value={text} aria-label={ariaLabel}
      onChange={e => { setText(e.target.value); commit(e.target.value) }}
      onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
      style={{
        width, height: 'var(--control-h-lg)', padding: '0 10px', borderRadius: 'var(--r)',
        border: `1px solid ${focused ? 'var(--accent)' : 'var(--border2)'}`,
        background: 'var(--surface2)', color: 'var(--text)', fontFamily: 'var(--mono)',
        fontSize: 'var(--font-base)', outline: 'none', textAlign: 'right', transition: 'border 0.12s',
      }} />
  )
}

function Row({ label, children, hint }) {
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
      <span style={ROW_LABEL}>{label}</span>
      {children}
      {hint && <span style={CAPTION}>{hint}</span>}
    </div>
  )
}

// ── One group ────────────────────────────────────────────────────────────────

function classNote(c, service) {
  switch (c.cls) {
    case 'unknown':
      if (c.note !== 'not_in_plex') return "The watch history couldn't be read, so nobody's plays can be."
      return service === 'sonarr'
        ? "Plex has no show in this series' folder. If it's in Plex, check the Plex path in Settings."
        : "Plex lists none of its files. If it's in Plex, check the Plex path in Settings."
    case 'kept': return c.note === 'tag' ? 'Tagged keep in the arr.' : 'Labelled keep in Plex.'
    case 'seasonal': return `Watched again at the same time of year: back in ${c.note}.`
    case 'upnext': return 'A later season of a show being watched now.'
    case 'new': return c.note === 'age_unknown' ? "No plays, and no added date to tell its age." : null
    default: return null
  }
}

function reasonText(r) {
  if (r.kind === 'client') return "The torrent client didn't answer, so its seed-time minimum can't be checked."
  if (r.kind === 'hnr') return `Seeded ${r.days} of the ${r.min} days ${r.tracker} asks for.`
  if (r.kind === 'seeders') return `${plural(r.seeders, 'seeder')} on ${r.tracker}, counting you.`
  return null
}

// The picked trackers as a readout names them: one by name, several by count.
const pickedText = picked => (picked.length === 1 ? picked[0] : `${picked.length} trackers`)

function GroupRow({ g, rank, today, windowDays, picked, last }) {
  const c = g.units.find(u => u.c.cls === g.cls)?.c || g.units[0].c
  const label = g.gate ? GATES[g.gate] : CLASSES[g.cls]?.label || g.cls
  const color = PILE_COLOR[g.pile]
  const link = g.units[0].link
  const service = g.units[0].service

  const watched = g.lastPlay != null ? `watched ${agoText(today, g.lastPlay)} ago` : 'never watched'
  const readouts = [watched]
  if (g.ageDays != null) readouts.push(`added ${agoText(today, today - g.ageDays)} ago`)
  if (g.live) {
    if (picked.length && !g.onPicked) {
      readouts.push(`not on ${picked.length === 1 ? picked[0] : 'the trackers picked'}`)
    } else {
      const on = picked.length ? ` on ${pickedText(picked)}` : ''
      readouts.push(`${g.yieldEstimated ? '≈' : ''}${formatBytes(g.yieldBytes)} up${on} ${g.yieldSince != null ? `since ${dayText(g.yieldSince, today)}` : `in ${windowDays}d`}`)
    }
    if (g.minSeeders != null) readouts.push(plural(g.minSeeders, 'seeder'))
  } else if (!g.regs.length) {
    readouts.push('not seeding')
  }

  const notes = []
  const cn = classNote(c, service)
  if (cn) notes.push(cn)
  for (const r of g.reasons) notes.push(reasonText(r))
  if (g.held > 0) notes.push(`${formatBytes(g.held)} would stay: another link outside this title holds it.`)
  if (g.copies > 0) notes.push(`Dedupe can link ${plural(g.copies, 'copy', 'copies')} of it without deleting anything.`)
  if (g.gone) notes.push(`${plural(g.gone, 'torrent')} of it left the client since the scan.`)
  if (g.outside.length && g.onPicked) notes.push(`Also on ${g.outside.join(', ')}, which the upload above leaves out.`)
  if (g.units.length > 1 && g.others.length === 0 && g.sub) notes.push('One torrent holds these seasons, so they go together.')
  if (g.others.length) notes.push(`One torrent holds these titles, so they go together: ${[g.title, ...g.others].join(', ')}.`)

  return (
    <div data-prune-row style={{ padding: '10px 14px', borderBottom: last ? 'none' : '1px solid var(--border)', display: 'flex', flexDirection: 'column', gap: 4 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0 }}>
        {rank != null && (
          <span style={{ ...READOUT, minWidth: 26, textAlign: 'right' }}>{rank}</span>
        )}
        <span style={{ ...ITEM_TITLE, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
          title={[g.title, ...g.others].join(', ')}>
          {g.title}
        </span>
        {g.sub && <span style={READOUT}>{g.sub}</span>}
        {g.others.length > 0 && <span style={CAPTION}>and {plural(g.others.length, 'more title')}</span>}
        {link && (
          <Button size="chip" tone={service === 'radarr' ? 'var(--yellow)' : 'var(--blue)'}
            href={link} target="_blank" rel="noopener noreferrer">
            {service} ↗
          </Button>
        )}
        <span style={{ flex: 1 }} />
        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 'var(--font-sm)', color, flexShrink: 0 }}>
          <Dot color={color} />{label}
        </span>
        <span style={{ ...READOUT, color: 'var(--text)', minWidth: 84, textAlign: 'right', flexShrink: 0 }}
          title="What deleting it frees: its library files and its torrents' own, less anything another link keeps">
          {formatBytes(g.freed)}
        </span>
      </div>
      <div style={{ ...READOUT, paddingLeft: rank != null ? 36 : 0 }}>{readouts.join(' · ')}</div>
      {notes.length > 0 && (
        <div style={{ ...CAPTION, paddingLeft: rank != null ? 36 : 0 }}>{notes.join(' ')}</div>
      )}
    </div>
  )
}

function Pile({ title, color, meta, desc, groups, ranked, today, windowDays, picked, cut }) {
  const [all, setAll] = useState(false)
  if (!groups.length) return null
  const shown = all ? groups : groups.slice(0, Math.max(SHOWN, cut ? cut.count : 0))
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <SectionHeading title={title} dot={color} meta={meta} desc={desc} />
      <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', overflow: 'hidden' }}>
        {shown.map((g, i) => (
          <React.Fragment key={g.id}>
            <GroupRow g={g} rank={ranked ? i + 1 : null} today={today} windowDays={windowDays}
              picked={picked} last={i === shown.length - 1} />
            {cut && cut.count === i + 1 && i < shown.length - 1 && (
              <div style={{ padding: '6px 14px', background: tint(ACCENT, 8), borderBottom: '1px solid var(--border)', ...CAPTION, color: 'var(--text)' }}>
                {cut.reached ? 'Your goal is reached above this line.' : 'Every candidate together falls short of your goal.'}
              </div>
            )}
          </React.Fragment>
        ))}
      </div>
      {groups.length > shown.length && (
        <Disclosure open={false} onClick={() => setAll(true)}>Show all {groups.length.toLocaleString()}</Disclosure>
      )}
    </div>
  )
}

// ── The page ─────────────────────────────────────────────────────────────────

const SOURCE_NAME = { tautulli: 'Tautulli', plex: 'Plex' }
const GOAL_UNITS = { GB: 1024 ** 3, TB: 1024 ** 4 }

export default function Prune({ onNavigate }) {
  const [data, setData] = useState(null)
  const [job, setJob] = useState(null)
  const [error, setError] = useState(null)
  const [prefs, setPrefsState] = useState(() => readPrefs(window.localStorage))
  const [filter, setFilterState] = useState(() => readFilter(window.sessionStorage))
  const [showThresholds, setShowThresholds] = useState(false)
  const [goal, setGoal] = useState('')
  const [goalUnit, setGoalUnit] = useState('TB')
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
  const groups = useMemo(() => filterGroups(allGroups, filter), [allGroups, filter])
  const picked = useMemo(() => pickedTrackers(data, filter), [data, filter])
  const ranked = useMemo(() => rankCandidates(groups), [groups])
  const guarded = useMemo(() => groups.filter(g => g.pile === 'protected').sort((a, b) => b.freed - a.freed), [groups])
  const unknown = useMemo(() => groups.filter(g => g.pile === 'unknown').sort((a, b) => b.freed - a.freed), [groups])
  const goalBytes = Number(goal) > 0 ? Number(goal) * GOAL_UNITS[goalUnit] : 0
  const cut = useMemo(() => goalCut(ranked, goalBytes), [ranked, goalBytes])
  const candidateBytes = ranked.reduce((s, g) => s + g.freed, 0)
  const today = data?.today

  const header = (
    <WorkflowHeader title="Prune" accent={ACCENT}
      blurb="Library titles that are safest to delete: big, not watched by the people you count, and not earning on the trackers you pick. A title goes with every torrent holding its files, so a pack's seasons go together. This page only lists. Nothing here deletes yet." />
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
  const statusBits = []
  if (w?.ok) {
    statusBits.push(`Plays from ${SOURCE_NAME[w.source] || w.source}`)
    statusBits.push(w.viewers === 'all' ? "everyone's counted" : `${plural(w.viewers, 'viewer')} counted`)
    if (w.movies_placed != null) statusBits.push(`${plural(w.movies_placed, 'movie')} and ${plural(w.shows_placed, 'show')} found in Plex`)
    statusBits.push(`${plural(w.joined, 'play')} matched to a title`)
    if (w.unjoined) statusBits.push(`${plural(w.unjoined, 'play')} of things Plex no longer lists`)
    if (w.source === 'plex') statusBits.push('finished plays only (Tautulli adds how far each got)')
  }
  if (data?.uploads?.first_day) statusBits.push(`upload measured since ${dayText(Math.floor(Date.parse(data.uploads.first_day + 'T00:00:00Z') / 86400000), today)}`)
  const trackers = data?.trackers || []
  const since = data?.today != null ? uploadSince(data, prefs.window) : null
  const estBefore = uploadEstimatedBefore(data, prefs.window)
  const onText = picked.length ? ` on ${pickedText(picked)}` : ''
  const showHint = filter.show === 'all'
    ? null
    : `${groups.length.toLocaleString()} of ${plural(allGroups.length, 'title')}: ${filter.show === 'none' ? 'nothing' : 'something'} uploaded${onText} ${since != null ? `since ${dayText(since, today)}` : `in ${prefs.window}d`}.`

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

      {data && (
        <>
          {statusBits.length > 0 && <div style={CAPTION}>{statusBits.join(' · ')}</div>}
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
              {plural(w.picks_ignored, 'viewer')} picked in Settings came from {w.source === 'tautulli' ? 'Plex' : 'Tautulli'}, which no longer supplies the plays. Pick again in Settings. Until then, everyone's plays count.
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

          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <StatBox label="Candidates" dot={ACCENT} value={ranked.length.toLocaleString()}
              sub={`could free ${formatBytes(candidateBytes)}`} />
            <StatBox label="Protected" dot="var(--green)" value={guarded.length.toLocaleString()}
              sub="kept, each for a reason it shows" />
            <StatBox label="Unknown" dot="var(--text-dim)" value={unknown.length.toLocaleString()}
              sub={w?.ok === false ? 'no watch history, so never candidates' : "Plex couldn't place them, so never candidates"} />
          </div>

          <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', padding: 18, display: 'flex', flexDirection: 'column', gap: 12 }}>
            <Row label="Rank by">
              <Segmented size="lg" label="Rank by" value={prefs.preset}
                options={[...Object.entries(PRESETS).map(([v, p]) => ({ value: v, label: p.label })), { value: 'custom', label: 'Custom' }]}
                onChange={v => setPrefs(withPreset(prefs, v))} />
            </Row>
            {prefs.preset === 'custom' && WEIGHT_KEYS.map(k => (
              <Row key={k} label={WEIGHT_LABELS[k]}>
                <Segmented size="lg" label={`${WEIGHT_LABELS[k]} weight`} value={prefs.weights[k]}
                  options={WEIGHT_OPTIONS} onChange={v => setPrefs(withWeight(prefs, k, v))} />
              </Row>
            ))}
            <Row label="Upload over"
              hint={since != null ? `Upload history starts ${dayText(since, today)}, so the window reaches back only that far.`
                : estBefore != null ? `Upload history starts ${dayText(estBefore, today)}. Earlier upload is estimated from each torrent's lifetime average (marked ≈), and a torrent idle since before the window counts none.`
                : null}>
              <Segmented size="lg" mono label="Upload window" value={prefs.window}
                options={WINDOWS.map(d => ({ value: d, label: `${d}d` }))}
                onChange={v => setPrefs({ ...prefs, window: v })} />
            </Row>
            {trackers.length > 1 && (
              <Row label="Upload on">
                <Segmented size="lg" multiple allLabel="All trackers" label="Trackers whose upload counts"
                  value={picked} options={trackers.map(t => ({ value: t, label: t }))}
                  onChange={v => setFilter({ ...filter, trackers: v })} />
              </Row>
            )}
            <Row label="Show" hint={showHint}>
              <Segmented size="lg" label="Show titles by upload" value={filter.show}
                options={[{ value: 'all', label: 'Every title' }, { value: 'none', label: 'No upload' }, { value: 'some', label: 'Some upload' }]}
                onChange={v => setFilter({ ...filter, show: v })} />
            </Row>
            <Row label="Goal">
              <span style={CAPTION}>Free</span>
              <NumberInput value={goal} min={0} max={100000} width={88} ariaLabel="Goal"
                onChange={v => setGoal(v ? String(v) : '')} />
              <Segmented size="lg" mono label="Goal unit" value={goalUnit}
                options={Object.keys(GOAL_UNITS).map(u => ({ value: u, label: u }))} onChange={setGoalUnit} />
            </Row>
            <Disclosure open={showThresholds} onClick={() => setShowThresholds(o => !o)}>Thresholds</Disclosure>
            {showThresholds && Object.keys(THRESHOLDS).map(k => {
              const [label, unit, hint] = THRESHOLD_LABELS[k]
              const [, lo, hi] = THRESHOLDS[k]
              return (
                <Row key={k} label={label} hint={hint}>
                  {unit === '≤' && <span style={READOUT}>≤</span>}
                  <NumberInput value={prefs[k]} min={lo} max={hi} ariaLabel={label}
                    onChange={v => setPrefs({ ...prefs, [k]: Math.round(v) })} />
                  {unit !== '≤' && <span style={CAPTION}>{unit}</span>}
                </Row>
              )
            })}
          </div>

          {cut && (
            <div style={{ padding: '14px 18px', borderRadius: 'var(--rl)', border: `1px solid ${tint(ACCENT, 35)}`, background: tint(ACCENT, 6), display: 'flex', flexDirection: 'column', gap: 4 }}>
              <span style={{ fontSize: 'var(--font-md)', fontWeight: 700, color: 'var(--text)' }}>
                {cut.reached
                  ? `The top ${plural(cut.count, 'title')} free ${formatBytes(cut.freed)}`
                  : `Every candidate together frees ${formatBytes(cut.freed)}, short of your goal`}
              </span>
              <span style={CAPTION}>
                {cut.reached
                  ? 'The line in the list below marks where your goal is reached.'
                  : 'Lower a threshold or a weight, or check the protected titles below.'}
              </span>
            </div>
          )}

          {groups.length === 0 && (allGroups.length > 0 ? (
            <EmptyState title="No title to show"
              sub={filter.show === 'none' ? `No title shows zero upload${onText} in this window.` : `No title has any upload${onText} in this window.`}>
              <Button onClick={() => setFilter({ ...filter, show: 'all' })}>Show every title</Button>
            </EmptyState>
          ) : (
            <EmptyState title="Nothing to list" sub="No title Sonarr or Radarr holds was found in the last scan." />
          ))}

          <Pile title="Candidates" color={ACCENT} groups={ranked} ranked today={today} windowDays={prefs.window}
            picked={picked} meta={`${ranked.length.toLocaleString()} · ${formatBytes(candidateBytes)}`} cut={cut}
            desc="Ranked by how little each is watched and earning, weighted as above. Nothing is selected, and nothing here deletes." />
          <Pile title="Protected" color="var(--green)" groups={guarded} today={today} windowDays={prefs.window}
            picked={picked} meta={guarded.length.toLocaleString()}
            desc="Watched, kept, new, or still owed seed time. Each says why." />
          <Pile title="Unknown" color="var(--text-dim)" groups={unknown} today={today} windowDays={prefs.window}
            picked={picked} meta={unknown.length.toLocaleString()}
            desc={w?.ok === false
              ? "The watch history couldn't be read, so nobody's plays can be. An unknown title is never a candidate."
              : "Plex couldn't place these, so nobody's plays can be read for them. An unknown title is never a candidate."} />
        </>
      )}
      <SpinKeyframes />
    </WorkflowPage>
  )
}
