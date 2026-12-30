import React, { useState, useEffect, useMemo, useCallback, useRef } from 'react'
import { api } from '../../api'
import { formatBytes } from '../../utils'
import {
  WorkflowPage, WorkflowHeader, EmptyState, WorkflowError, WorkflowWarning, Segmented, Button,
  StatBox, Dot, ITEM_TITLE, SectionHeading, Disclosure, Spinner, SpinKeyframes, useAuditComplete, tint,
  Checkbox, ActionBar, RadioMark,
} from './shared'
import { RangeFilter, usePruneSelection } from './ListFilters'
import { DeleteDialog, IgnoredList, PrunedList, usePruneOp } from './PruneDelete'
import { useToast } from '../Toast'
import {
  readPrefs, writePrefs, withPreset, withWeight, buildGroups, rankCandidates, sectionsOf, inUse,
  readFilter, writeFilter, filterGroups, isFiltered, onWatch, withoutFilters, pickedTrackers,
  uploadSince, uploadEstimatedBefore, withClassLevel, classesAtDefaults, withClassDefaults, classTally,
  levelOf, pileOf, seasonLabel, libraryStats, badges, typicalText, summaryText,
  ignoreEntries, ignoredRows, selectionOf,
  leavingTitles, leavingSince, groupLeaving, leavingDiff, isoDay, LEAVING_SIZES, LEAVING_SIZE,
  PRESETS, WEIGHT_KEYS, WINDOWS, IDLE_MONTHS, THRESHOLDS, CLASSES, CLASS_KEYS, GATES, SIZE_FIELD, agoText, dayText,
} from './pruneRules'

// ── Prune (PRUNE, prompts/active/PRUNE.md) ───────────────────────────────────
//
// Library titles that are safest to delete, and the ways off the list: delete
// them (`PruneDelete.jsx`), or ignore them. The server sends facts;
// `pruneRules.js` classifies and ranks, so a weight moved re-ranks at once.
// Nothing is ever selected for the user, and only a candidate can be deleted.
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
  plays_plex: "Reading Plex's watch history",
  client: 'Asking the torrent client',
}

const WEIGHT_LABELS = { size: 'Size', watch: 'Watch history', yield: 'Upload', age: 'Age' }
const WEIGHT_OPTIONS = [
  { value: 0, label: 'Off' }, { value: 1, label: 'Low' }, { value: 2, label: 'Normal' }, { value: 3, label: 'High' },
]
const WEIGHT_WORD = { 3: 'high', 2: 'normal', 1: 'low', 0: 'off' }
// A class's prune priority (P16): Never keeps it protected.
const LEVEL_OPTIONS = [
  { value: 'never', label: 'Never' }, { value: 'low', label: 'Low' },
  { value: 'normal', label: 'Normal' }, { value: 'high', label: 'High' },
]
const LEVEL_LABEL = Object.fromEntries(LEVEL_OPTIONS.map(o => [o.value, o.label]))

const plural = (n, word, many) => `${n.toLocaleString()} ${n === 1 ? word : (many || `${word}s`)}`
// "a", "a and b", "a, b and c".
const listText = xs => (xs.length < 2 ? xs.join('') : `${xs.slice(0, -1).join(', ')} and ${xs[xs.length - 1]}`)

// What a preset weighs, in words: "Watch history high; size, upload and age low."
function weightsText(weights) {
  const by = {}
  for (const k of WEIGHT_KEYS) (by[weights[k]] ||= []).push(WEIGHT_LABELS[k].toLowerCase())
  const s = [3, 2, 1, 0].filter(v => by[v]).map(v => `${listText(by[v])} ${WEIGHT_WORD[v]}`).join('; ')
  return `${s.charAt(0).toUpperCase()}${s.slice(1)}.`
}

// ── Small pieces ─────────────────────────────────────────────────────────────

const ROW_LABEL = { fontSize: 'var(--font-base)', fontWeight: 600, color: 'var(--text)' }
// The label column, and the options' own, narrower by their indent (`RankOptions`)
// so every control starts on one line.
const LABEL_W = 140
const INDENT = 19
const CAPTION = { fontSize: 'var(--font-sm)', color: 'var(--text-dim)', lineHeight: 1.5 }
const READOUT = { fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }

function NumberInput({ value, onChange, min, max, width = 72, ariaLabel, small = false }) {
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
        width, height: small ? 'var(--control-h)' : 'var(--control-h-lg)', padding: small ? '0 8px' : '0 10px', borderRadius: 'var(--r)',
        border: `1px solid ${focused ? 'var(--accent)' : 'var(--border2)'}`,
        background: 'var(--surface2)', color: 'var(--text)', fontFamily: 'var(--mono)',
        fontSize: 'var(--font-base)', outline: 'none', textAlign: 'right', transition: 'border 0.12s',
      }} />
  )
}

// `sub` is a ranking's own option, under *Rank by*: indented with a lighter
// label and the smaller control height. `head` is a Custom section's, indented
// but as strong as *Rank by*. A hint too long for the line wraps under the
// control, not under the label.
function Row({ label, children, hint, sub = false, head = false }) {
  const h = sub || head ? 'var(--control-h)' : 'var(--control-h-lg)'
  return (
    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
      <div style={{ ...ROW_LABEL, ...(sub ? { fontWeight: 500, color: 'var(--text-dim)' } : null), width: sub || head ? LABEL_W - INDENT : LABEL_W, flexShrink: 0, minHeight: h, display: 'flex', alignItems: 'center' }}>
        {label}
      </div>
      <div style={{ flex: 1, minWidth: 0, minHeight: h, display: 'flex', alignItems: 'center', gap: '4px 12px', flexWrap: 'wrap' }}>
        {children}
        {hint && <span style={CAPTION}>{hint}</span>}
      </div>
    </div>
  )
}

// ── One group ────────────────────────────────────────────────────────────────

// Why a movie or season is in its class, with the numbers that put it there
// (P16). The readouts above it say when it was last played and added, so this
// says what was played and the rule's own number, never those again.
function classWhy(c, u, prefs) {
  const sonarr = u.service === 'sonarr'
  const months = n => plural(n, 'month')
  const partly = sonarr
    ? `${Math.min(c.finished ?? 0, c.of ?? 0)} of ${plural(c.of ?? 0, 'episode')} finished`
    : `Played to ${c.best ?? 0}%, short of the ${prefs.finishedPct}% that counts as finished`
  const whole = sonarr ? 'Every episode finished' : 'Finished'
  switch (c.cls) {
    case 'unknown':
      if (c.note !== 'not_in_plex') return "The watch history couldn't be read, so nobody's plays can be."
      return sonarr
        ? "Plex has no show in this series' folder. If it's in Plex, check the Plex path in Settings."
        : "Plex lists none of its files. If it's in Plex, check the Plex path in Settings."
    case 'kept': return c.note === 'tag' ? 'Tagged keep in the arr.' : 'Labelled keep in Plex.'
    case 'regular': return `Finished plays spread across ${plural(c.span ?? 0, 'day')}: watched regularly.`
    case 'seasonal': return `Watched again at the same time of year: back in ${c.note}.`
    case 'upnext': return `Never played, and an earlier season was played in the last ${plural(prefs.recentDays, 'day')}.`
    case 'new':
      return c.note === 'age_unknown' ? "No plays, and no added date to tell its age."
        : `Never played. It's Shelf once it's been in the library ${plural(prefs.newDays, 'day')}.`
    case 'shelf': return `Never played, in the library ${plural(prefs.newDays, 'day')} or more.`
    case 'recent': return `${whole}. It's Done once nobody's played it for ${months(prefs.doneMonths)}.`
    case 'done': return `${whole}, and nobody's played it for ${months(prefs.doneMonths)} or more.`
    case 'inprogress': return `${partly}. It's Abandoned once nobody's played it for ${months(prefs.abandonedMonths)}.`
    case 'abandoned': return `${partly}, and nobody's played it for ${months(prefs.abandonedMonths)} or more.`
    default: return null
  }
}

// The rank's parts, for the rank number's hover: each factor as how strongly
// it says delete (0–100) and its weight.
function scoreTitle(g, prefs) {
  if (!g.keep) return undefined
  const w = prefs.weights
  const part = k => `${WEIGHT_LABELS[k]} ${Math.round((1 - g.keep[k]) * 100)}${w[k] ? ` (weight ${WEIGHT_WORD[w[k]]})` : ' (off)'}`
  return `Scores ${Math.round(g.score * 100)} of 100, the weighted average of ${WEIGHT_KEYS.map(part).join(', ')}. The higher, the sooner it ranks.`
}

function reasonText(r) {
  if (r.kind === 'client') return "The torrent client didn't answer, so its seed-time minimum can't be checked."
  if (r.kind === 'hnr') return `Seeded ${r.days} of the ${r.min} days ${r.tracker} asks for.`
  if (r.kind === 'seeders') return `${plural(r.seeders, 'seeder')} on ${r.tracker}, counting you.`
  return null
}

// The picked trackers as a readout names them: one by name, several by count.
const pickedText = picked => (picked.length === 1 ? picked[0] : `${picked.length} trackers`)

// What made a candidate one, each as where it stands in the library (P17). A
// badge can't be clicked, so it's a pill, and it takes no hue of its own: the
// furthest out are told by a brighter comparison, and by the number it says.
function Badge({ b }) {
  return (
    <span title={b.title} style={{
      display: 'inline-flex', alignItems: 'baseline', gap: 7, padding: '2px 10px', borderRadius: 'var(--r-pill)',
      background: 'var(--surface3)', fontSize: 'var(--font-sm)', lineHeight: 1.5, whiteSpace: 'nowrap', color: 'var(--text)',
    }}>
      {b.text}
      {b.stand && (
        <span style={{ color: b.far ? ACCENT : 'var(--text-dim)', fontWeight: b.far ? 600 : 400 }}>{b.stand}</span>
      )}
    </span>
  )
}

// A row that isn't a candidate says the same facts plainly: nothing flagged it.
function readouts(g, today, prefs, picked) {
  const out = [g.lastPlay != null ? `watched ${agoText(today, g.lastPlay)} ago` : 'never watched']
  if (g.ageDays != null) out.push(`added ${agoText(today, today - g.ageDays)} ago`)
  if (g.live) {
    if (picked.length && !g.onPicked) {
      out.push(`not on ${picked.length === 1 ? picked[0] : 'the trackers picked'}`)
    } else {
      const on = picked.length ? ` on ${pickedText(picked)}` : ''
      out.push(`${g.yieldEstimated ? '≈' : ''}${formatBytes(g.yieldBytes)} up${on} ${g.yieldSince != null ? `since ${dayText(g.yieldSince, today)}` : `in ${prefs.window}d`}`)
    }
    if (g.minSeeders != null) out.push(plural(g.minSeeders, 'seeder'))
  } else if (!g.regs.length) {
    out.push('not seeding')
  }
  return out
}

// Three lines: the title, what stands out about it, and that in a sentence.
function GroupRow({ g, rank, today, prefs, picked, lib, last, checked, onToggle, leaving }) {
  const candidate = g.pile === 'candidate'
  const shownUnit = g.units.find(u => u.c.cls === g.cls) || g.units[0]
  const label = g.gate ? GATES[g.gate] : CLASSES[g.cls]?.label || g.cls

  // The class's own rule, with its numbers. Several seasons: say which one the
  // class is for. Held back by a gate: the label names the gate, so the
  // sentence names the class.
  let why = classWhy(shownUnit.c, shownUnit, prefs)
  if (why && g.units.length > 1 && shownUnit.service === 'sonarr') why = `${seasonLabel([shownUnit.season])}: ${why}`
  if (why && g.gate) why = `${CLASSES[g.cls]?.label || g.cls}. ${why}`

  const notes = candidate ? [summaryText(g, prefs, today, picked, formatBytes)] : why ? [why] : []
  for (const r of g.reasons) notes.push(reasonText(r))
  if (g.held > 0) notes.push(`${formatBytes(g.held)} would stay: another link outside this title holds it.`)
  if (g.copies > 0) notes.push(`Dedupe can link ${plural(g.copies, 'copy', 'copies')} of it without deleting anything.`)
  if (g.gone) notes.push(`${plural(g.gone, 'torrent')} of it left the client since the scan.`)
  if (g.outside.length && g.onPicked) notes.push(`Also on ${g.outside.join(', ')}, which the upload above leaves out.`)
  if (g.units.length > 1 && g.others.length === 0 && g.sub) notes.push('One torrent holds these seasons, so they go together.')
  if (g.others.length) notes.push(`One torrent holds these titles, so they go together: ${[g.title, ...g.others].join(', ')}.`)
  // In Plex's Leaving Soon (P21): since when, and whether the next update keeps it.
  const since = leaving?.since(g)
  if (since) {
    notes.push(`In Leaving Soon in Plex since ${dayText(isoDay(since.slice(0, 10)), today)}${
      leaving.keeps(g) ? '.' : `. The next update takes it out, since it isn't in the top ${leaving.size} now.`}`)
  }
  const indent = { paddingLeft: rank != null ? 61 : 25 }

  return (
    <div data-prune-row onClick={onToggle} style={{ padding: '11px 14px', borderBottom: last ? 'none' : '1px solid var(--border)', cursor: 'pointer', background: checked ? tint(ACCENT, 4) : undefined, display: 'flex', flexDirection: 'column', gap: candidate ? 6 : 4 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0 }}>
        <Checkbox checked={checked} onChange={onToggle} />
        {rank != null && (
          <span style={{ ...READOUT, minWidth: 26, textAlign: 'right' }} title={scoreTitle(g, prefs)}>{rank}</span>
        )}
        <span style={{ ...ITEM_TITLE, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
          title={[g.title, ...g.others].join(', ')}>
          {g.title}
        </span>
        {g.sub && <span style={READOUT}>{g.sub}</span>}
        {g.others.length > 0 && <span style={CAPTION}>and {plural(g.others.length, 'more title')}</span>}
        <span style={{ flex: 1 }} />
        <span title={candidate ? why || undefined : undefined}
          style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 'var(--font-sm)', color: PILE_COLOR[g.pile], flexShrink: 0 }}>
          <Dot color={PILE_COLOR[g.pile]} />{label}
        </span>
        <span style={{ ...READOUT, color: 'var(--text)', minWidth: 84, textAlign: 'right', flexShrink: 0 }}
          title="What deleting it frees: its library files and its torrents' own, less anything another link keeps">
          {formatBytes(g.freed)}
        </span>
      </div>
      {candidate ? (
        <div data-prune-badges style={{ ...indent, display: 'flex', flexWrap: 'wrap', gap: 6 }}>
          {badges(g, lib, prefs, today, picked, formatBytes).map(b => <Badge key={b.key} b={b} />)}
        </div>
      ) : (
        <div style={{ ...READOUT, ...indent }}>{readouts(g, today, prefs, picked).join(' · ')}</div>
      )}
      {notes.length > 0 && <div style={{ ...CAPTION, ...indent }}>{notes.join(' ')}</div>}
    </div>
  )
}

// `shown` is the rows on screen, which is all the heading's checkbox selects.
function Pile({ title, color, meta, desc, groups, shown, onShowAll, selected, onToggle, ranked, today, prefs, picked, lib, leaving }) {
  if (!groups.length) return null
  const keys = shown.map(g => g.key)
  const every = keys.every(k => selected.has(k))
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <SectionHeading title={title} dot={color} meta={meta} desc={desc}
        check={{ checked: every, indeterminate: !every && keys.some(k => selected.has(k)), onChange: () => onToggle(keys) }} />
      <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', overflow: 'hidden' }}>
        {shown.map((g, i) => (
          <GroupRow key={g.id} g={g} rank={ranked ? i + 1 : null} today={today} prefs={prefs}
            picked={picked} lib={lib} last={i === shown.length - 1} leaving={leaving}
            checked={selected.has(g.key)} onToggle={() => onToggle([g.key])} />
        ))}
      </div>
      {groups.length > shown.length && (
        <Disclosure open={false} onClick={onShowAll}>Show all {groups.length.toLocaleString()}</Disclosure>
      )}
    </div>
  )
}

// ── The watch classes (P16) ──────────────────────────────────────────────────
//
// Every class in the order a movie or season is tested against them, each with
// its rule, the numbers that set it (edited where the rule says them), how
// much of the library is in it, and its prune priority.

const RULE = { fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.6 }
// Each row is a grid of its own, so the columns are fixed widths: the last is
// wide enough for the priority track's four options on one line, and the
// track keeps its own width inside it.
const COLS = '150px minmax(280px, 1fr) 120px 260px'

function ClassRule({ cls, prefs, field }) {
  // A number another row sets, said as a figure.
  const n = (k, unit) => <span style={{ fontFamily: 'var(--mono)', fontSize: 'var(--font-sm)' }}>{plural(prefs[k], unit)}</span>
  switch (cls) {
    case 'unknown': return <>Plex can't place it, or the watch history couldn't be read.</>
    case 'kept': return <>It has your keep label in Plex, or your keep tag in Sonarr or Radarr (both set in Settings).</>
    case 'regular': return <>Finished plays spread across {field('regularGapDays', 'days')} or more, the latest within {field('regularMonths', 'months', '.')} A season watched through once doesn't count, however long it took.</>
    case 'seasonal': return <>The same film or episode finished again a year or more later, within three weeks of the same date. It lapses after two years without one.</>
    case 'upnext': return <>Never played, and someone played an earlier season of the show in the last {field('recentDays', 'days', '.')}</>
    case 'new': return <>Never played, and added under {n('newDays', 'day')} ago.</>
    case 'shelf': return <>Never played, and added {field('newDays', 'days')} ago or more.</>
    case 'recent': return <>Finished (a season: every episode), last played under {n('doneMonths', 'month')} ago.</>
    case 'done': return <>Finished (a season: every episode), and nobody's played it for {field('doneMonths', 'months')} or more.</>
    case 'inprogress': return <>Started and not finished, last played under {n('abandonedMonths', 'month')} ago.</>
    case 'abandoned': return <>Started and not finished, and nobody's played it for {field('abandonedMonths', 'months')} or more.</>
    default: return null
  }
}

function ClassTable({ prefs, setPrefs, tally }) {
  // A number the rule says, as a field. Punctuation that ends the sentence goes
  // inside, or it can wrap onto a line of its own.
  const field = (k, unit, after = '') => (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, verticalAlign: 'middle' }}>
      <NumberInput small value={prefs[k]} min={THRESHOLDS[k][1]} max={THRESHOLDS[k][2]} width={64}
        ariaLabel={`${k} (${unit})`} onChange={v => setPrefs({ ...prefs, [k]: Math.round(v) })} />
      <span>{unit}{after}</span>
    </span>
  )
  const count = t => (
    <span style={READOUT}>{t.n ? `${t.n.toLocaleString()} · ${formatBytes(t.bytes)}` : '0'}</span>
  )
  const head = { ...CAPTION, fontWeight: 600 }
  const line = { display: 'grid', gridTemplateColumns: COLS, columnGap: 16, alignItems: 'center', padding: '6px 0', borderTop: '1px solid var(--border)' }
  const pileColor = cls => PILE_COLOR[pileOf(prefs, cls)]
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <div style={{ ...CAPTION, fontSize: 'var(--font-base)', maxWidth: 820 }}>
        Each movie or season takes the first class below that fits. A class whose priority is Never is protected,
        in every ranking. The others are candidates: the higher the priority, the sooner they rank, and within a
        class, the longer nobody's played a title (or, never played, the longer it's been in the library). How much
        the priority counts against size, upload and age is the ranking's: high in Watched, low in Seed-first and
        Space saver, and yours to set in Custom.
      </div>
      <div style={{ ...RULE, display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 8, minHeight: 'var(--control-h)' }}>
        <span>A play counts as finished at</span>
        <NumberInput small value={prefs.finishedPct} min={THRESHOLDS.finishedPct[1]} max={THRESHOLDS.finishedPct[2]} width={64}
          ariaLabel="Finished at (percent)" onChange={v => setPrefs({ ...prefs, finishedPct: Math.round(v) })} />
        <span>% of it. Plex's own history lists finished plays only.</span>
      </div>
      <div style={{ overflowX: 'auto' }}>
        <div style={{ minWidth: 860 }}>
          <div style={{ ...line, borderTop: 'none' }}>
            <span style={head}>Class</span>
            <span style={head}>When</span>
            <span style={head}>Movies and seasons</span>
            <span style={head}>Prune priority</span>
          </div>
          {Object.keys(CLASSES).map(k => (
            <div key={k} style={line}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, ...ROW_LABEL }}>
                <Dot color={pileColor(k)} />{CLASSES[k].label}
              </span>
              <span style={RULE}><ClassRule cls={k} prefs={prefs} field={field} /></span>
              {count(tally.classes[k])}
              {CLASSES[k].fixed
                ? <span style={CAPTION}>{CLASSES[k].fixed === 'unknown' ? 'Never a candidate' : 'Always protected'}</span>
                : <span style={{ justifySelf: 'start' }}>
                    <Segmented label={`${CLASSES[k].label} prune priority`} value={levelOf(prefs, k)}
                      options={LEVEL_OPTIONS} onChange={v => setPrefs(withClassLevel(prefs, k, v))} />
                  </span>}
            </div>
          ))}
        </div>
      </div>
      {!classesAtDefaults(prefs) && (
        <div><Button size="sm" onClick={() => setPrefs(withClassDefaults(prefs))}>Put the classes back to their defaults</Button></div>
      )}
    </div>
  )
}

// The closed panel's one line: which classes are candidates, at what priority.
function classSummary(prefs) {
  const order = { high: 0, normal: 1, low: 2 }
  const cands = CLASS_KEYS.filter(k => levelOf(prefs, k) !== 'never')
    .sort((a, b) => order[levelOf(prefs, a)] - order[levelOf(prefs, b)])
  if (!cands.length) return 'Every class is protected, so nothing is a candidate.'
  return `Candidates: ${listText(cands.map(k => `${CLASSES[k].label} (${LEVEL_LABEL[levelOf(prefs, k)].toLowerCase()})`))}. Every other class is protected.`
}

// ── Each ranking's options (P17) ─────────────────────────────────────────────
//
// Only what the ranking is about: Watched shows the watch history's, Seed-first
// the upload's and seeding's, Space saver the size's, and Custom all four, each
// under its weight. `pruneRules.SECTIONS` is the list, and `inUse` is what keeps
// an option that isn't shown from being applied.

const monthsLabel = m => (m === 0 ? 'Any' : m < 12 ? `${m}mo` : `${m / 12}y`)
const IDLE_OPTIONS = IDLE_MONTHS.map(m => ({ value: m, label: monthsLabel(m) }))
const PLAYS_OPTIONS = [
  { value: 'all', label: 'Every title' }, { value: 'never', label: 'Never played' },
  { value: 'started', label: 'Not finished' }, { value: 'finished', label: 'Finished' },
]
const UPLOAD_OPTIONS = [
  { value: 'all', label: 'Every title' }, { value: 'some', label: 'Some upload' },
  { value: 'none', label: 'No upload' }, { value: 'not', label: 'Not seeding' },
]

function WatchOptions({ prefs, setPrefs, filter, setFilter, tally }) {
  const [open, setOpen] = useState(false)
  return (
    <>
      <Row sub label="Show">
        <Segmented label="Show titles by plays" value={filter.plays} options={PLAYS_OPTIONS}
          onChange={v => setFilter({ ...filter, plays: v })} />
      </Row>
      <Row sub label="Not played for" hint="Never played counts from when it was added.">
        <Segmented label="Not played for" value={filter.idle} options={IDLE_OPTIONS}
          onChange={v => setFilter({ ...filter, idle: v })} />
      </Row>
      <Row sub label={<div><Disclosure open={open} onClick={() => setOpen(o => !o)}>Watch classes</Disclosure></div>}
        hint={open ? null : classSummary(prefs)} />
      {open && <ClassTable prefs={prefs} setPrefs={setPrefs} tally={tally} />}
    </>
  )
}

function UploadOptions({ prefs, setPrefs, filter, setFilter, tally, data, picked, onNavigate }) {
  const trackers = data.trackers || []
  const since = uploadSince(data, prefs.window)
  const estBefore = uploadEstimatedBefore(data, prefs.window)
  const minimums = Object.values(data.tracker_rules || {}).some(r => r.min_seed_days > 0)
  return (
    <>
      <Row sub label="Upload over"
        hint={since != null ? `Upload history starts ${dayText(since, data.today)}, so the window reaches back only that far.`
          : estBefore != null ? `Upload history starts ${dayText(estBefore, data.today)}. Earlier upload is estimated from each torrent's lifetime average (marked ≈), and a torrent idle since before the window counts none.`
          : null}>
        <Segmented mono label="Upload window" value={prefs.window}
          options={WINDOWS.map(d => ({ value: d, label: `${d}d` }))}
          onChange={v => setPrefs({ ...prefs, window: v })} />
      </Row>
      {trackers.length > 1 && (
        <Row sub label="Upload on">
          <Segmented multiple allLabel="All trackers" label="Trackers whose upload counts"
            value={picked} options={trackers.map(t => ({ value: t, label: t }))}
            onChange={v => setFilter({ ...filter, trackers: v })} />
        </Row>
      )}
      <Row sub label="Show">
        <Segmented label="Show titles by upload" value={filter.show} options={UPLOAD_OPTIONS}
          onChange={v => setFilter({ ...filter, show: v })} />
      </Row>
      <Row sub label="Last seeders"
        hint={`seeders or fewer, counting you, protects a title. ${tally.gates.seeders.toLocaleString()} held back. 0 turns it off.`}>
        <NumberInput small value={prefs.lastSeeders} min={THRESHOLDS.lastSeeders[1]} max={THRESHOLDS.lastSeeders[2]} width={64}
          ariaLabel="Last seeders" onChange={v => setPrefs({ ...prefs, lastSeeders: Math.round(v) })} />
      </Row>
      <Row sub label="Seed time owed">
        <span style={CAPTION}>
          {minimums ? `${plural(tally.gates.hnr, 'title')} held back until ${tally.gates.hnr === 1 ? 'it has' : 'they have'} seeded as long as ${tally.gates.hnr === 1 ? 'its' : 'their'} tracker asks.`
            : 'No tracker has a minimum seed time set, so none is checked.'}
        </span>
        <Button size="sm" variant="ghost" onClick={() => onNavigate({ tab: 'config', section: 'media_server' })}>
          {minimums ? 'Change the minimums' : 'Set minimums'}
        </Button>
      </Row>
    </>
  )
}

function SizeOptions({ prefs, setPrefs, filter, setFilter }) {
  const perFile = prefs.sizeBy === 'file'
  return (
    <>
      <Row sub label="Biggest by"
        hint={perFile ? 'The average file, so one oversized film outranks a long season of small episodes.'
          : 'Everything deleting the title would free.'}>
        <Segmented label="Biggest by" value={prefs.sizeBy}
          options={[{ value: 'title', label: 'Whole title' }, { value: 'file', label: 'Per file' }]}
          onChange={v => setPrefs({ ...prefs, sizeBy: v })} />
      </Row>
      <Row sub label={perFile ? 'Size per file' : 'Size range'}>
        <RangeFilter bare field={SIZE_FIELD} value={filter.size} onChange={v => setFilter({ ...filter, size: v })} />
      </Row>
    </>
  )
}

const SECTION_OPTIONS = { watch: WatchOptions, yield: UploadOptions, size: SizeOptions }
const SECTION_TITLE = { watch: 'Watch history', yield: 'Upload and seeding', size: 'Size', age: 'Age' }

function RankOptions(props) {
  const { prefs, setPrefs } = props
  const custom = prefs.preset === 'custom'
  return (
    <div data-prune-options={prefs.preset} style={{
      borderLeft: `2px solid ${tint(ACCENT, 55)}`, paddingLeft: INDENT - 3, marginLeft: 1,
      display: 'flex', flexDirection: 'column', gap: custom ? 14 : 8,
    }}>
      {sectionsOf(prefs).map((k, i) => {
        const Options = SECTION_OPTIONS[k]
        return (
          <div key={k} style={{ display: 'flex', flexDirection: 'column', gap: 8, ...(i > 0 ? { borderTop: '1px solid var(--border)', paddingTop: 14 } : null) }}>
            {custom && (
              <Row head label={SECTION_TITLE[k]} hint={k === 'age' ? 'How long ago it was added.' : null}>
                <Segmented label={`${SECTION_TITLE[k]} weight`} value={prefs.weights[k]}
                  options={WEIGHT_OPTIONS} onChange={v => setPrefs(withWeight(prefs, k, v))} />
              </Row>
            )}
            {Options && <Options {...props} />}
          </div>
        )
      })}
    </div>
  )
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

const CARD = { background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)' }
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
  const [whole, setWhole] = useState({})        // the piles showing every row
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

  // What the ranking on screen uses: an option it doesn't show isn't applied.
  const use = useMemo(() => inUse(prefs, filter), [prefs, filter])
  const allGroups = useMemo(() => (data?.units ? buildGroups(data, use.prefs, use.filter) : []), [data, use])
  const listed = useMemo(() => allGroups.filter(g => g.pile !== 'ignored'), [allGroups])
  const groups = useMemo(() => filterGroups(listed, use.filter), [listed, use])
  const picked = useMemo(() => pickedTrackers(data, use.filter), [data, use])
  const ranked = useMemo(() => rankCandidates(groups), [groups])
  const guarded = useMemo(() => groups.filter(g => g.pile === 'protected').sort((a, b) => b.freed - a.freed), [groups])
  const unknown = useMemo(() => groups.filter(g => g.pile === 'unknown').sort((a, b) => b.freed - a.freed), [groups])
  const candidateBytes = ranked.reduce((s, g) => s + g.freed, 0)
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
    return { size: leaveN, since: g => groupLeaving(g, since), keeps: g => top.has(g.key) }
  }, [data, ranked, leaveN])

  const shown = useMemo(() => {
    const rows = (k, gs) => (whole[k] ? gs : gs.slice(0, SHOWN))
    return { candidate: rows('candidate', ranked), protected: rows('protected', guarded), unknown: rows('unknown', unknown) }
  }, [whole, ranked, guarded, unknown])
  const onScreen = useMemo(() => [...shown.candidate, ...shown.protected, ...shown.unknown], [shown])
  const keys = useMemo(() => [
    ...onScreen.map(g => g.key),
    ...(aside.ignored ? ignored.map(e => `i:${e.id}`) : []),
    ...(aside.pruned ? pruned.map(r => `d:${r.id}`) : []),
  ], [onScreen, aside, ignored, pruned])
  usePruneSelection(keys, setSelected)
  const sel = useMemo(() => selectionOf(selected, onScreen, ignored, pruned), [selected, onScreen, ignored, pruned])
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
    : `Ignored ${plural(sel.titles.length, 'title')}. ${sel.titles.length === 1 ? "It's" : "They're"} under Ignored titles, above the list.`)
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
    state: data.leaving, diff: leaveDiff, size: leaveN, filtered: isFiltered(use.filter), today: data.today,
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
      blurb="Library titles that are safest to delete: big, not watched by the people you count, and not earning on the trackers you pick. A title goes with every torrent holding its files, so a pack's seasons go together. Delete the ones you pick, or ignore one to keep it off the list." />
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
    // Merged (P15): Tautulli's plays, and the views only Plex's history has.
    const merged = (w.sources || []).length > 1
    statusBits.push(`Plays from ${(w.sources || [w.source]).map(s => SOURCE_NAME[s] || s).join(' and ')}`)
    statusBits.push(w.viewers === 'all' ? "everyone's counted" : `${plural(w.viewers, 'viewer')} counted`)
    if (w.movies_placed != null) statusBits.push(`${plural(w.movies_placed, 'movie')} and ${plural(w.shows_placed, 'show')} found in Plex`)
    statusBits.push(`${plural(w.joined, 'play')} matched to a title${merged && w.joined_plex ? `, ${w.joined_plex.toLocaleString()} only in Plex's history` : ''}`)
    if (w.unjoined) statusBits.push(`${plural(w.unjoined, 'play')} of things Plex no longer lists`)
    if (w.plex_unmatched) statusBits.push(`${plural(w.plex_unmatched, 'play')} in Plex's history counted though their account couldn't be matched to one of Tautulli's`)
    if (!merged) statusBits.push('finished plays only (Tautulli adds how far each got)')
  }
  if (data?.uploads?.first_day) statusBits.push(`upload measured since ${dayText(Math.floor(Date.parse(data.uploads.first_day + 'T00:00:00Z') / 86400000), today)}`)
  const filtered = isFiltered(use.filter)
  const unknownHidden = onWatch(use.filter) ? listed.filter(g => g.pile === 'unknown').length : 0
  const typical = lib.n ? typicalText(lib, use.prefs, formatBytes) : null
  const pile = { selected, onToggle: toggle, today, prefs: use.prefs, picked, lib, leaving: leaveRows }
  const tooMany = sel.candidates.length > most
  const running = !!opId && !ended
  const summary = [
    sel.titles.length > 0 && `${plural(sel.titles.length, 'title')} selected`,
    sel.candidates.length > 0 && `up to ${formatBytes(sel.freed)} freed`,
    sel.blocked > 0 && `${sel.blocked === sel.titles.length ? (sel.blocked === 1 ? "it can't" : "none can") : `${sel.blocked} can't`} be deleted, only ignored`,
    tooMany && `${most} at most can be deleted at a time`,
    !tooMany && running && sel.candidates.length > 0 && 'a delete is already running',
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

          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <StatBox label="Candidates" dot={ACCENT} value={ranked.length.toLocaleString()}
              sub={`could free ${formatBytes(candidateBytes)}`} />
            <StatBox label="Protected" dot="var(--green)" value={guarded.length.toLocaleString()}
              sub="kept, each for a reason it shows" />
            <StatBox label="Unknown" dot="var(--text-dim)" value={unknown.length.toLocaleString()}
              sub={w?.ok === false ? 'no watch history, so never candidates' : "Plex couldn't place them, so never candidates"} />
          </div>

          <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', padding: 18, display: 'flex', flexDirection: 'column', gap: 12 }}>
            <Row label="Rank by" hint={prefs.preset !== 'custom' ? weightsText(prefs.weights) : null}>
              <Segmented size="lg" label="Rank by" value={prefs.preset}
                options={[...Object.entries(PRESETS).map(([v, p]) => ({ value: v, label: p.label })), { value: 'custom', label: 'Custom' }]}
                onChange={v => setPrefs(withPreset(prefs, v))} />
            </Row>
            <RankOptions prefs={prefs} setPrefs={setPrefs} filter={filter} setFilter={setFilter}
              tally={tally} data={data} picked={picked} onNavigate={onNavigate} />
            {filtered && (
              <div style={{ display: 'flex', alignItems: 'center', gap: '4px 12px', flexWrap: 'wrap' }}>
                <span style={CAPTION}>
                  Showing {groups.length.toLocaleString()} of {plural(listed.length, 'title')}.
                  {unknownHidden > 0 && ` ${plural(unknownHidden, 'Unknown title')} ${unknownHidden === 1 ? 'is' : 'are'} left out, since nobody's plays can be read for ${unknownHidden === 1 ? 'it' : 'them'}.`}
                </span>
                <Button size="sm" variant="ghost" onClick={() => setFilter(withoutFilters(filter))}>Clear filters</Button>
              </div>
            )}
          </div>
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
                  <span style={CAPTION}>Ignored titles stay off the list in every ranking and can't be deleted from here. Select one to stop ignoring it.</span>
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

          {groups.length === 0 && (allGroups.length > 0 && !listed.length ? (
            <EmptyState title="Nothing left to list" sub="Every title in the library is ignored." />
          ) : listed.length > 0 ? (
            <EmptyState title="No title to show" sub="No title passes the filters set under Rank by.">
              <Button onClick={() => setFilter(withoutFilters(filter))}>Clear filters</Button>
            </EmptyState>
          ) : (
            <EmptyState title="Nothing to list" sub="No title Sonarr or Radarr holds was found in the last scan." />
          ))}

          <Pile {...pile} title="Candidates" color={ACCENT} groups={ranked} ranked shown={shown.candidate}
            onShowAll={() => setWhole(w => ({ ...w, candidate: true }))} meta={`${ranked.length.toLocaleString()} · ${formatBytes(candidateBytes)}`}
            desc={`Each badge is something that put a title here. A percentage is where it stands in your whole library: "biggest 3%" is among the largest 3% of titles.${typical ? ` ${typical}` : ''}`} />
          <Pile {...pile} title="Protected" color="var(--green)" groups={guarded} shown={shown.protected}
            onShowAll={() => setWhole(w => ({ ...w, protected: true }))} meta={guarded.length.toLocaleString()}
            desc="Watched, kept, new, or still owed seed time. They're protected whichever ranking is picked, and each says why." />
          <Pile {...pile} title="Unknown" color="var(--text-dim)" groups={unknown} shown={shown.unknown}
            onShowAll={() => setWhole(w => ({ ...w, unknown: true }))} meta={unknown.length.toLocaleString()}
            desc={w?.ok === false
              ? "The watch history couldn't be read, so nobody's plays can be. An unknown title is never a candidate."
              : "Plex couldn't place these, so nobody's plays can be read for them. An unknown title is never a candidate."} />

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
              {sel.candidates.length > 0 && (
                <Button variant="danger" disabled={busy || tooMany || running}
                  onClick={() => setDeleting(ignoreEntries(sel.candidates))}>
                  Delete {plural(sel.candidates.length, 'title')}…
                </Button>
              )}
            </ActionBar>
          )}
        </>
      )}
      {(deleting || (opId && showOp)) && (
        <DeleteDialog titles={deleting || []} list={data} listError={error} lastSeeders={prefs.lastSeeders}
          client={data?.client || 'the client'}
          opId={deleting ? null : opId} op={op} lost={opLost}
          onDeleting={onDeleting} onStale={onStale} onClose={closeDialog} onNavigate={onNavigate} />
      )}
      <SpinKeyframes />
    </WorkflowPage>
  )
}
