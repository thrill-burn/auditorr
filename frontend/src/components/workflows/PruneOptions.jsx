import React, { useState, useEffect } from 'react'
import { formatBytes } from '../../utils'
import { Segmented, Button, Dot, Disclosure, SearchInput } from './shared'
import { RangeFilter } from './ListFilters'
import { ACCENT, PILE_COLOR, CAPTION, READOUT, CARD, WEIGHT_LABELS, WEIGHT_WORD, plural, listText } from './PruneTable'
import {
  withPreset, withWeight, withClassLevel, classesAtDefaults, withClassDefaults, levelOf, pileOf,
  uploadSince, uploadEstimatedBefore, dayText, withoutFilters,
  PRESETS, WEIGHT_KEYS, WEIGHTS, WINDOWS, IDLE_MONTHS, THRESHOLDS, CLASSES, CLASS_KEYS, SIZE_FIELD,
} from './pruneRules'

// ── Prune's controls (P23) ───────────────────────────────────────────────────
//
// The ranking card is three rows and the same shape in every ranking: what it
// ranks by, what the figures are measured by, and, closed, what's protected.
// The filters are a bar of their own over the table, as on Triage and Cleanup.
// Every option is on screen in every ranking, so every one of them applies.

const WEIGHT_OPTIONS = WEIGHTS.map(v => ({ value: v, label: WEIGHT_WORD[v] }))
// A class's prune priority (P16): Never keeps it protected.
const LEVEL_OPTIONS = [
  { value: 'never', label: 'Never' }, { value: 'low', label: 'Low' }, { value: 'high', label: 'High' },
]
const LEVEL_LABEL = Object.fromEntries(LEVEL_OPTIONS.map(o => [o.value, o.label]))

// What a preset weighs, in words: "Watch history high; size, upload and age low."
function weightsText(weights) {
  const by = {}
  for (const k of WEIGHT_KEYS) (by[weights[k]] ||= []).push(WEIGHT_LABELS[k].toLowerCase())
  const s = [3, 1, 0].filter(v => by[v]).map(v => `${listText(by[v])} ${WEIGHT_WORD[v].toLowerCase()}`).join('; ')
  return `${s.charAt(0).toUpperCase()}${s.slice(1)}.`
}

// ── Small pieces ─────────────────────────────────────────────────────────────

const ROW_LABEL = { fontSize: 'var(--font-base)', fontWeight: 600, color: 'var(--text)' }
const LABEL_W = 116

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

// A row of the card: its label, then its controls, which wrap beside it.
function Row({ label, children }) {
  return (
    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
      <div style={{ ...ROW_LABEL, width: LABEL_W, flexShrink: 0, minHeight: 'var(--control-h-lg)', display: 'flex', alignItems: 'center' }}>{label}</div>
      <div style={{ flex: 1, minWidth: 0, minHeight: 'var(--control-h-lg)', display: 'flex', alignItems: 'center', gap: '8px 20px', flexWrap: 'wrap' }}>
        {children}
      </div>
    </div>
  )
}

// One control with its own small label.
const Labelled = ({ label, children }) => (
  <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: '4px 8px', minWidth: 0, maxWidth: '100%' }}>
    <span style={{ ...CAPTION, whiteSpace: 'nowrap' }}>{label}</span>
    {children}
  </div>
)

// ── The watch classes (P16) ──────────────────────────────────────────────────
//
// Every class in the order a movie or season is tested against them, each with
// its rule, the numbers that set it (edited where the rule says them), how
// much of the library is in it, and its prune priority.

const RULE = { fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.6 }
// Each row is a grid of its own, so the columns are fixed widths: the last is
// wide enough for the priority track's options on one line, and the
// track keeps its own width inside it.
const COLS = '150px minmax(280px, 1fr) 120px 200px'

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
        in every ranking, though you can still pick one of its titles by hand. The others are candidates: the longer
        nobody's played a title (or, never played, the longer it's been in the library), the sooner it ranks, and Low
        counts half as much as High. How much the priority counts against size, upload and age is the
        ranking's: high in Watched, low in Seed-first and Space saver, and yours to set in Custom.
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
  const order = { high: 0, low: 1 }
  const cands = CLASS_KEYS.filter(k => levelOf(prefs, k) !== 'never')
    .sort((a, b) => order[levelOf(prefs, a)] - order[levelOf(prefs, b)])
  if (!cands.length) return 'Every class is protected, so nothing is a candidate.'
  return `Candidates: ${listText(cands.map(k => `${CLASSES[k].label} (${LEVEL_LABEL[levelOf(prefs, k)].toLowerCase()})`))}. Every other class is protected.`
}

// ── What's protected ─────────────────────────────────────────────────────────

// How many titles the seeding rules alone hold back, by which.
function gatesText(gates) {
  const by = [
    gates.hnr > 0 && `${plural(gates.hnr, 'title')} for seed time owed`,
    gates.seeders > 0 && `${plural(gates.seeders, 'title')} for being among the last seeders`,
    gates.client > 0 && `${plural(gates.client, 'title')} until the torrent client answers`,
  ].filter(Boolean)
  return by.length ? ` The seeding rules hold back ${listText(by)}.` : ''
}

function Protected({ prefs, setPrefs, tally, data, onNavigate }) {
  const [open, setOpen] = useState(false)
  const minimums = Object.values(data.tracker_rules || {}).some(r => r.min_seed_days > 0)
  return (
    <>
      <div style={{ display: 'flex', alignItems: 'baseline', flexWrap: 'wrap', gap: '4px 12px' }}>
        <div style={{ ...ROW_LABEL, flexShrink: 0 }}>
          <Disclosure open={open} onClick={() => setOpen(o => !o)}><span style={ROW_LABEL}>What's protected</span></Disclosure>
        </div>
        <span data-prune-protected style={{ ...CAPTION, flex: '1 1 320px' }}>{classSummary(prefs)}{gatesText(tally.gates)}</span>
      </div>
      {open && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, borderTop: '1px solid var(--border)', paddingTop: 14 }}>
          <ClassTable prefs={prefs} setPrefs={setPrefs} tally={tally} />
          <Row label="Last seeders">
            <NumberInput small value={prefs.lastSeeders} min={THRESHOLDS.lastSeeders[1]} max={THRESHOLDS.lastSeeders[2]} width={64}
              ariaLabel="Last seeders" onChange={v => setPrefs({ ...prefs, lastSeeders: Math.round(v) })} />
            <span style={CAPTION}>seeders or fewer, counting you, protects a title. {tally.gates.seeders.toLocaleString()} held back. 0 turns it off.</span>
          </Row>
          <Row label="Seed time owed">
            <span style={CAPTION}>
              {minimums ? `${plural(tally.gates.hnr, 'title')} held back until ${tally.gates.hnr === 1 ? 'it has' : 'they have'} seeded as long as ${tally.gates.hnr === 1 ? 'its' : 'their'} tracker asks.`
                : 'No tracker has a minimum seed time set, so none is checked.'}
            </span>
            <Button size="sm" variant="ghost" onClick={() => onNavigate({ tab: 'config', section: 'media_server' })}>
              {minimums ? 'Change the minimums' : 'Set minimums'}
            </Button>
          </Row>
        </div>
      )}
    </>
  )
}

// ── The ranking card ─────────────────────────────────────────────────────────

export function RankingCard({ prefs, setPrefs, filter, setFilter, tally, data, picked, onNavigate }) {
  const custom = prefs.preset === 'custom'
  const trackers = data.trackers || []
  const since = uploadSince(data, prefs.window)
  const estBefore = uploadEstimatedBefore(data, prefs.window)
  const history = since != null ? `Upload history starts ${dayText(since, data.today)}, so the window reaches back only that far.`
    : estBefore != null ? `Upload before ${dayText(estBefore, data.today)} is estimated from each torrent's lifetime average, and marked ≈.` : null
  return (
    <div data-prune-options={prefs.preset} style={{ ...CARD, padding: '14px 18px', display: 'flex', flexDirection: 'column', gap: 12 }}>
      <Row label="Rank by">
        <Segmented size="lg" label="Rank by" value={prefs.preset}
          options={[...Object.entries(PRESETS).map(([v, p]) => ({ value: v, label: p.label })), { value: 'custom', label: 'Custom' }]}
          onChange={v => setPrefs(withPreset(prefs, v))} />
        {!custom && <span style={CAPTION}>{weightsText(prefs.weights)}</span>}
      </Row>
      {custom && (
        <Row label="Weights">
          {WEIGHT_KEYS.map(k => (
            <Labelled key={k} label={WEIGHT_LABELS[k]}>
              <Segmented label={`${WEIGHT_LABELS[k]} weight`} value={prefs.weights[k]} options={WEIGHT_OPTIONS}
                onChange={v => setPrefs(withWeight(prefs, k, v))} />
            </Labelled>
          ))}
        </Row>
      )}
      <Row label="Measured by">
        <Labelled label="Upload over">
          <Segmented mono label="Upload window" value={prefs.window} options={WINDOWS.map(d => ({ value: d, label: `${d}d` }))}
            onChange={v => setPrefs({ ...prefs, window: v })} />
        </Labelled>
        {trackers.length > 1 && (
          <Labelled label="Upload on">
            <Segmented multiple allLabel="All trackers" label="Trackers whose upload counts"
              value={picked} options={trackers.map(t => ({ value: t, label: t }))}
              onChange={v => setFilter({ ...filter, trackers: v })} />
          </Labelled>
        )}
        <Labelled label="Size by">
          <Segmented label="Size by" value={prefs.sizeBy}
            options={[{ value: 'title', label: 'Whole title', title: 'Everything deleting the title would free' },
              { value: 'file', label: 'Per file', title: 'The average file, so one oversized film outranks a long season of small episodes' }]}
            onChange={v => setPrefs({ ...prefs, sizeBy: v })} />
        </Labelled>
        {history && <span style={CAPTION}>{history}</span>}
      </Row>
      <Protected prefs={prefs} setPrefs={setPrefs} tally={tally} data={data} onNavigate={onNavigate} />
    </div>
  )
}

// ── The filter bar ───────────────────────────────────────────────────────────

const monthsLabel = m => (m === 0 ? 'Any' : m < 12 ? `${m}mo` : `${m / 12}y`)
const IDLE_OPTIONS = IDLE_MONTHS.map(m => ({ value: m, label: monthsLabel(m) }))
const PLAYS_OPTIONS = [
  { value: 'all', label: 'Any' }, { value: 'never', label: 'Never' },
  { value: 'started', label: 'Not finished' }, { value: 'finished', label: 'Finished' },
]
const UPLOAD_OPTIONS = [
  { value: 'all', label: 'Any' }, { value: 'some', label: 'Some' },
  { value: 'none', label: 'None' }, { value: 'not', label: 'Not seeding' },
]

// The search only finds rows. The rest also decide what's ranked, and so what
// Leaving Soon holds, which is why they have a count line and it doesn't.
export function PruneFilterBar({ filter, setFilter, q, setQ, perFile, filtered, shown, total, unknownHidden, found }) {
  return (
    <div data-prune-filters style={{ ...CARD, borderRadius: 'var(--r)', padding: '10px 14px', display: 'flex', flexDirection: 'column', gap: 8 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: '8px 18px', flexWrap: 'wrap' }}>
        <SearchInput value={q} onChange={setQ} placeholder="Find a title…" width={200} />
        <Labelled label="Plays">
          <Segmented label="Show titles by plays" value={filter.plays} options={PLAYS_OPTIONS} onChange={v => setFilter({ ...filter, plays: v })} />
        </Labelled>
        <Labelled label="Upload">
          <Segmented label="Show titles by upload" value={filter.show} options={UPLOAD_OPTIONS} onChange={v => setFilter({ ...filter, show: v })} />
        </Labelled>
        <Labelled label="Not played for">
          <Segmented mono label="Not played for" value={filter.idle} options={IDLE_OPTIONS} onChange={v => setFilter({ ...filter, idle: v })} />
        </Labelled>
        <Labelled label={perFile ? 'Size per file' : 'Size'}>
          <RangeFilter bare field={SIZE_FIELD} value={filter.size} onChange={v => setFilter({ ...filter, size: v })} />
        </Labelled>
      </div>
      {filtered && (
        <div style={{ display: 'flex', alignItems: 'center', gap: '4px 12px', flexWrap: 'wrap' }}>
          <span style={CAPTION}>
            Showing {shown.toLocaleString()} of {plural(total, 'title')}.
            {unknownHidden > 0 && ` ${plural(unknownHidden, 'Unknown title')} ${unknownHidden === 1 ? 'is' : 'are'} left out, since nobody's plays can be read for ${unknownHidden === 1 ? 'it' : 'them'}.`}
          </span>
          <Button size="sm" variant="ghost" onClick={() => setFilter(withoutFilters(filter))}>Clear filters</Button>
        </div>
      )}
      {found}
    </div>
  )
}
