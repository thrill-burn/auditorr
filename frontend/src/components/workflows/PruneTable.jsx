import React, { useState, useRef, useLayoutEffect, useMemo, useCallback, memo } from 'react'
import { formatBytes } from '../../utils'
import { Segmented, Dot, ITEM_TITLE, Checkbox, SortHeader, DETAIL, tint } from './shared'
import {
  COLUMNS, BARS, FAR_OUT, CLASSES, GATES, columnsFor, sortDir, watchedOf, barOf, scoreParts, scoreOf, typicalOf,
  summaryText, seasonLabel, regStateText, spanText, dayText, isoDay, levelOf,
} from './pruneRules'

// ── Prune's table (P23) ──────────────────────────────────────────────────────
//
// Every title on one table: a candidate, a protected title and an unknown one
// read the same way, and State says which it is. A click on a row opens it, and
// its checkbox selects it. The rules (columns, order, bars, the score's parts)
// are `pruneRules.js`'s; this file draws them.

export const ACCENT = 'var(--cyan)'
export const PILE_COLOR = { candidate: ACCENT, protected: 'var(--green)', unknown: 'var(--text-dim)' }

export const CAPTION = { fontSize: 'var(--font-sm)', color: 'var(--text-dim)', lineHeight: 1.5 }
export const READOUT = { fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }
export const CARD = { background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)' }

export const plural = (n, word, many) => `${n.toLocaleString()} ${n === 1 ? word : (many || `${word}s`)}`
// "a", "a and b", "a, b and c".
export const listText = xs => (xs.length < 2 ? xs.join('') : `${xs.slice(0, -1).join(', ')} and ${xs[xs.length - 1]}`)

export const WEIGHT_LABELS = { size: 'Size', watch: 'Watch history', yield: 'Upload', age: 'Age' }
export const WEIGHT_WORD = { 3: 'High', 1: 'Low', 0: 'Off' }

// ── What a row says in words ─────────────────────────────────────────────────

// Why a movie or season is in its class, with the numbers that put it there
// (P16): what was played, and the rule's own number.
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

// A group's class and why, named for the season it comes from in a pack:
// "Watched recently. S02: Every episode finished. It's Done once…".
export function groupWhy(g, prefs) {
  const u = g.units.find(x => x.c.cls === g.cls) || g.units[0]
  const why = classWhy(u.c, u, prefs)
  const of = why && g.units.length > 1 && u.service === 'sonarr' ? `${seasonLabel([u.season])}: ${why}` : why
  return `${CLASSES[g.cls]?.label || g.cls}. ${of || ''}`.trim()
}

function reasonText(r) {
  if (r.kind === 'client') return "The torrent client didn't answer, so its seed-time minimum can't be checked."
  if (r.kind === 'hnr') return `Seeded ${r.days} of the ${r.min} days ${r.tracker} asks for.`
  if (r.kind === 'seeders') return `${plural(r.seeders, 'seeder')} on ${r.tracker}, counting you.`
  return null
}

const stateLabel = g => (g.gate ? GATES[g.gate] : CLASSES[g.cls]?.label || g.cls)

function notesOf(g) {
  const notes = g.reasons.map(reasonText)
  if (g.held > 0) notes.push(`${formatBytes(g.held)} would stay: another link outside this title holds it.`)
  if (g.copies > 0) notes.push(`Dedupe can link ${plural(g.copies, 'copy', 'copies')} of it without deleting anything.`)
  if (g.gone) notes.push(`${plural(g.gone, 'torrent')} of it left the client since the scan.`)
  if (g.outside.length && g.onPicked) notes.push(`Also on ${g.outside.join(', ')}, which the upload above leaves out.`)
  if (g.units.length > 1 && g.others.length === 0 && g.sub) notes.push('One torrent holds these seasons, so they go together.')
  if (g.others.length) notes.push(`One torrent holds these titles, so they go together: ${[g.title, ...g.others].join(', ')}.`)
  return notes.filter(Boolean)
}

// ── The columns ──────────────────────────────────────────────────────────────

const WIDTH = Object.fromEntries(COLUMNS.map(c => [c.key, c.width]))
const gridOf = cols => cols.map(k => (k === 'title' ? 'minmax(0, 1fr)' : `${WIDTH[k]}px`)).join(' ')
const LEFT = new Set(['title', 'state'])
const SCORE_W = 32       // the score's own room, so ranks line up under the # and scores under Score

const headerOf = prefs => ({
  rank: ['# Score', "The ranking's order. Each candidate's rank, then how strongly it says prune, out of 100"],
  title: ['Title', 'Sort by title'],
  state: ['State', "Its watch class, or what's holding it. Sorts the classes with the highest prune priority first"],
  size: prefs.sizeBy === 'file' ? ['Per file', 'The average file. Biggest first']
    : ['Size', "What deleting it frees: its library files and its torrents' own, less anything another link keeps. Biggest first"],
  idle: ['Unplayed for', "How long since anyone counted played it, or since it was added if nobody has. Longest first"],
  watched: ['Watched', 'How much of it anyone counted has finished. Least first'],
  upload: [`Upload ${prefs.window}d`, `What it uploaded in the last ${prefs.window} days on the trackers that count (≈ is partly an estimate). Least first`],
  seeders: ['Seeders', 'The fewest seeders any of its trackers has, counting you. Most first'],
  seeded: ['Seeded', 'How long it has seeded. Longest first'],
  age: ['Added', 'How long ago it was added. Oldest first'],
})

const DASH = <span style={{ color: 'var(--text-dim)' }}>—</span>
const Word = ({ children }) => <span style={{ fontFamily: 'var(--sans)' }}>{children}</span>

function valueOf(key, g) {
  switch (key) {
    case 'size': return formatBytes(g.measure)
    case 'idle': return spanText(g.idle)
    case 'watched': { const w = watchedOf(g); return w && (w.word ? <Word>{w.text}</Word> : w.text) }
    case 'upload':
      if (!g.yieldKnown) return null
      return g.onPicked ? `${g.yieldEstimated ? '≈' : ''}${formatBytes(g.yieldBytes)}` : <Word>Not seeding</Word>
    case 'seeders': return g.minSeeders == null ? null : g.minSeeders.toLocaleString()
    case 'seeded': return spanText(g.seedDays)
    case 'age': return spanText(g.ageDays)
    default: return null
  }
}

// What the column says about a title when it's hovered, bar and all.
const barTitle = b => (!b ? undefined
  : `Further out than ${Math.round(b.share * 100)}% of the ${b.n.toLocaleString()} titles in your library${b.off ? '. The ranking leaves this out' : ''}`)

// Every cell of a row sits on one baseline: the row's grid aligns them on it,
// and a bar hangs below its value without taking part, so a column with bars
// reads on the same line as one without.
const cell = (extra) => ({ padding: '0 8px', minWidth: 0, position: 'relative', ...extra })
const ROW_PAD = 12

// A value with its bar under it. The furthest out are cyan and heavier, so the
// mark never rests on the hue alone.
function Figure({ children, bar, barred }) {
  return (
    <div role="cell" title={barTitle(bar)} style={cell({ textAlign: 'right', opacity: bar?.off ? 0.55 : 1 })}>
      <span data-prune-text style={{ ...READOUT, color: 'var(--text)', fontWeight: bar?.far ? 700 : 400, whiteSpace: 'nowrap' }}>{children ?? DASH}</span>
      {barred && (
        <span data-prune-bar={bar ? bar.share.toFixed(4) : ''} style={{ position: 'absolute', left: 8, right: 8, top: 'calc(100% + 2px)', height: 3, borderRadius: 2, background: bar ? 'var(--surface3)' : 'transparent', overflow: 'hidden' }}>
          {bar && <span style={{ display: 'block', height: '100%', borderRadius: 2, width: `${Math.max(2, bar.share * 100)}%`, background: bar.far ? ACCENT : 'var(--text-dim)' }} />}
        </span>
      )}
    </div>
  )
}

const State = ({ g }) => (
  <span title={stateLabel(g)} style={{ display: 'flex', alignItems: 'baseline', gap: 6, minWidth: 0, fontSize: 'var(--font-sm)', color: PILE_COLOR[g.pile] }}>
    <span style={{ alignSelf: 'center', display: 'flex' }}><Dot color={PILE_COLOR[g.pile]} /></span>
    <span data-prune-text style={{ minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{stateLabel(g)}</span>
  </span>
)

const Chevron = ({ open }) => (
  <svg aria-hidden="true" width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="var(--text-dim)" strokeWidth="2.5"
    strokeLinecap="round" strokeLinejoin="round" style={{ flexShrink: 0, alignSelf: 'center', transform: open ? 'rotate(90deg)' : 'none', transition: 'transform 0.15s' }}>
    <polyline points="9 18 15 12 9 6" />
  </svg>
)

// ── An opened row ────────────────────────────────────────────────────────────

const SUBHEAD = { fontSize: 'var(--font-md)', fontWeight: 600, color: 'var(--text)' }
const Section = ({ title, children }) => (
  <div style={{ display: 'flex', flexDirection: 'column', gap: 6, minWidth: 0 }}>
    <div style={SUBHEAD}>{title}</div>
    {children}
  </div>
)

// Lines of cells under small headings, scrolling inside itself if it must.
function Lines({ head, rows, cols, minWidth }) {
  const line = { display: 'grid', gridTemplateColumns: cols, columnGap: 14, alignItems: 'baseline', padding: '4px 0' }
  return (
    <div style={{ overflowX: 'auto' }}>
      <div style={{ minWidth }}>
        <div style={line}>{head.map((h, i) => <span key={i} style={{ ...CAPTION, textAlign: h.right ? 'right' : 'left', whiteSpace: 'nowrap' }}>{h.label ?? h}</span>)}</div>
        {rows.map((r, i) => (
          <div key={i} style={{ ...line, borderTop: '1px solid var(--border)' }}>
            {r.map((c, j) => <span key={j} style={{ ...READOUT, color: 'var(--text)', textAlign: head[j].right ? 'right' : 'left', minWidth: 0, overflowWrap: 'anywhere' }}>{c}</span>)}
          </div>
        ))}
      </div>
    </div>
  )
}
const right = label => ({ label, right: true })

// Each factor's value, weight and points, down to the score.
function HowItScored({ g, prefs }) {
  const parts = scoreParts(g, prefs)
  if (!parts) return null
  const allOff = parts.every(p => !p.weight)
  const says = {
    size: <>{formatBytes(g.measure)}{prefs.sizeBy === 'file' && <Word> a file</Word>}</>,
    watch: <Word>{CLASSES[g.cls]?.label}, {levelOf(prefs, g.cls)} priority</Word>,
    yield: g.onPicked ? `${g.yieldEstimated ? '≈' : ''}${formatBytes(g.yieldBytes)} in ${prefs.window}d` : <Word>Not seeding</Word>,
    age: g.ageDays == null ? <Word>Not known</Word> : spanText(g.ageDays),
  }
  return (
    <Section title="How it scored">
      <Lines cols="minmax(88px, 1fr) minmax(110px, 1.6fr) 56px 76px" minWidth={330}
        head={['Factor', 'This title', 'Weight', right('Points')]}
        rows={[
          ...parts.map(p => [<Word>{WEIGHT_LABELS[p.key]}</Word>, says[p.key], <Word>{WEIGHT_WORD[p.weight]}</Word>,
            <span data-prune-points={p.points}>{p.points} of {p.max}</span>]),
          [<Word><b>Score</b></Word>, '', '', <b data-prune-score={scoreOf(g)}>{scoreOf(g)} of 100</b>],
        ]} />
      {allOff && <div style={CAPTION}>Every weight is Off, so size decides it alone.</div>}
    </Section>
  )
}

function Torrents({ g, prefs, windowAt }) {
  if (!g.regs.length) return null
  return (
    <Section title={plural(g.regs.length, 'torrent')}>
      <Lines cols="minmax(110px, 1.6fr) minmax(76px, 1fr) 52px 50px 72px 72px" minWidth={500}
        head={['Tracker', 'State', right('Seeded'), right('Seeders'), right(`Up ${prefs.window}d`), right('Up in all')]}
        rows={g.regs.map(r => {
          if (r.gone || r.unknown) return [r.tracker, <Word>{r.gone ? 'Left the client' : "Couldn't ask"}</Word>, '—', '—', '—', '—']
          const up = r.up?.[windowAt]
          return [r.tracker, <Word>{regStateText(r.state)}</Word>, r.seeding_time == null ? '—' : spanText(r.seeding_time / 86400),
            r.seeders == null || r.seeders < 0 ? '—' : r.seeders.toLocaleString(),
            up == null ? '—' : `${r.est?.[windowAt] ? '≈' : ''}${formatBytes(up)}`, r.uploaded == null ? '—' : formatBytes(r.uploaded)]
        })} />
    </Section>
  )
}

function Units({ g }) {
  if (g.units.length < 2) return null
  const show = g.others.length === 0
  return (
    <Section title={g.units.every(u => u.service === 'sonarr') ? plural(g.units.length, 'season') : plural(g.units.length, 'title')}>
      <Lines cols="minmax(90px, 1.4fr) minmax(110px, 1fr) 76px" minWidth={300} head={[show ? 'Season' : 'Title', 'Class', right('In library')]}
        rows={g.units.map(u => {
          const season = u.service === 'sonarr' ? seasonLabel([u.season]) : ''
          return [show && season ? season : <><Word>{u.title}</Word> {season}</>, <Word>{CLASSES[u.c.cls]?.label}</Word>, formatBytes(u.bytes)]
        })} />
    </Section>
  )
}

function Opened({ g, ctx, cols, since, stays }) {
  const { prefs, today, picked, windowAt, leavingSize } = ctx
  const candidate = g.pile === 'candidate'
  const header = headerOf(prefs)
  // What a narrow table has no column for is here.
  const hidden = COLUMNS.map(c => c.key).filter(k => !cols.includes(k) && k !== 'state')
  const say = g.pile !== 'unknown' && summaryText(g, prefs, today, picked, formatBytes)
  const why = [
    groupWhy(g, prefs),
    ...notesOf(g),
    since && `In Leaving Soon in Plex since ${dayText(isoDay(since.slice(0, 10)), today)}${
      stays ? '.' : `. The next update takes it out, since it isn't in the top ${leavingSize} now.`}`,
  ].filter(Boolean)
  return (
    <div data-prune-opened style={{ padding: '2px 18px 16px 34px', display: 'flex', flexDirection: 'column', gap: 14, cursor: 'default' }}>
      <div style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.6, maxWidth: 820, display: 'flex', flexDirection: 'column', gap: 4 }}>
        {say && <span>{say}</span>}
        <span>{why.join(' ')}</span>
      </div>
      {hidden.length > 0 && (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 18px' }}>
          {hidden.map(k => (
            <span key={k} style={CAPTION}>{header[k][0]} <span style={{ ...READOUT, color: 'var(--text)' }}>{valueOf(k, g) ?? '—'}</span></span>
          ))}
        </div>
      )}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 340px), 1fr))', gap: '16px 32px', alignItems: 'start' }}>
        {candidate && <HowItScored g={g} prefs={prefs} />}
        <Torrents g={g} prefs={prefs} windowAt={windowAt} />
        <Units g={g} />
      </div>
    </div>
  )
}

// ── One row ──────────────────────────────────────────────────────────────────

// Memoized, and every prop of a row that hasn't changed is the same object, so
// ticking one renders one.
const Row = memo(function Row({ g, rank, cols, ctx, checked, open, since, stays, onToggle, onOpen }) {
  const { prefs, lib } = ctx
  const has = k => cols.includes(k)
  // Beside the title, on its line. Where it's tight the notes give way before
  // the title does; the opened row says them in full.
  const note = { ...CAPTION, minWidth: 0, flexShrink: 100, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }
  const beside = [
    g.sub && <span key="sub" data-prune-text style={{ ...READOUT, flexShrink: 0, whiteSpace: 'nowrap' }}>{g.sub}</span>,
    g.others.length > 0 && <span key="others" style={note}>and {plural(g.others.length, 'more title')}</span>,
    since && <span key="soon" style={note}>Leaving Soon</span>,
  ].filter(Boolean)
  const key = e => {
    if (e.target !== e.currentTarget) return
    if (e.key === 'Enter') { e.preventDefault(); onOpen(g.key) }
    else if (e.key === ' ') { e.preventDefault(); onToggle([g.key]) }
  }
  return (
    <div role="rowgroup" style={{ borderTop: '1px solid var(--border)', background: checked ? tint(ACCENT, 5) : open ? 'var(--surface2)' : undefined }}>
      <div role="row" data-prune-row={g.pile} data-key={g.key} className="table-row" tabIndex={0} aria-expanded={open} aria-selected={checked}
        onClick={() => onOpen(g.key)} onKeyDown={key}
        style={{ display: 'grid', gridTemplateColumns: gridOf(cols), alignItems: 'baseline', padding: `${ROW_PAD}px 0`, cursor: 'pointer' }}>
        {cols.map(k => {
          if (k === 'pick') {
            return (
              <div key={k} role="cell" onClick={e => { e.stopPropagation(); onToggle([g.key]) }}
                style={{ display: 'flex', alignSelf: 'stretch', alignItems: 'center', justifyContent: 'flex-end', margin: `-${ROW_PAD}px 0` }}>
                <Checkbox checked={checked} onChange={() => onToggle([g.key])} />
              </div>
            )
          }
          if (k === 'rank') {
            return (
              <div key={k} role="cell" style={cell({ display: 'flex', alignItems: 'baseline', justifyContent: 'flex-end' })}>
                <span data-prune-text data-prune-rank={rank ?? ''} style={{ ...READOUT, color: 'var(--text)', fontWeight: 700 }}>{rank ?? DASH}</span>
                <span data-prune-text style={{ ...READOUT, width: SCORE_W, flexShrink: 0, textAlign: 'right' }}>{g.score == null ? '' : scoreOf(g)}</span>
              </div>
            )
          }
          if (k === 'title') {
            return (
              <div key={k} role="cell" style={cell()}>
                <span style={{ display: 'flex', alignItems: 'baseline', gap: 7, minWidth: 0 }}>
                  <Chevron open={open} />
                  <span data-prune-text title={[g.title, ...g.others].join(', ')}
                    style={{ ...ITEM_TITLE, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{g.title}</span>
                  {beside}
                </span>
                {!has('state') && <div style={{ paddingLeft: 17 }}><State g={g} /></div>}
              </div>
            )
          }
          if (k === 'state') return <div key={k} role="cell" style={cell()}><State g={g} /></div>
          return <Figure key={k} barred={!!BARS[k]} bar={BARS[k] ? barOf(g, lib, k, prefs) : null}>{valueOf(k, g)}</Figure>
        })}
      </div>
      {open && <Opened g={g} ctx={ctx} cols={cols} since={since} stays={stays} />}
    </div>
  )
})

// The library's medians, in the same columns.
function TypicalRow({ typical, cols }) {
  const text = {
    size: formatBytes(typical.size), idle: spanText(typical.idle), age: spanText(typical.age),
    upload: typical.upload == null ? null : formatBytes(typical.upload),
    seeders: typical.seeders == null ? null : typical.seeders.toLocaleString(), seeded: spanText(typical.seeded),
  }
  return (
    <div role="row" data-prune-typical title="The middle of your library in each column. Upload, seeders and seeded are over the titles that are seeding"
      style={{ display: 'grid', gridTemplateColumns: gridOf(cols), padding: '7px 0', alignItems: 'baseline', borderTop: '1px solid var(--border)', background: 'var(--surface2)' }}>
      {cols.map(k => (k === 'title'
        ? <div key={k} role="cell" style={cell({ paddingLeft: 25 })}><span style={{ ...CAPTION, whiteSpace: 'nowrap' }}>Typical title</span></div>
        : <div key={k} role="cell" style={cell({ textAlign: 'right' })}>{k in text && <span style={{ ...READOUT, whiteSpace: 'nowrap' }}>{text[k] ?? '—'}</span>}</div>))}
    </div>
  )
}

// ── The table ────────────────────────────────────────────────────────────────

const Strip = ({ children }) => (
  <div style={{ padding: '6px 14px', borderTop: '1px solid var(--border)', background: 'var(--surface2)', ...CAPTION }}>{children}</div>
)

// `rows` are the ones on screen, in order, and `pinned` the selected ones that
// a filter, a search or the first hundred would have dropped. `ranks` is each
// candidate's place in the ranking, by key.
export function PruneTable({ rows, pinned, ranks, sort, onSort, selected, onToggle, ctx, leaving, empty }) {
  const box = useRef(null)
  const [width, setWidth] = useState(0)
  const [open, setOpen] = useState(() => new Set())
  useLayoutEffect(() => {
    const el = box.current
    const read = () => setWidth(el.clientWidth)
    read()
    const ro = new ResizeObserver(read)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])
  const onOpen = useCallback(key => setOpen(prev => {
    const next = new Set(prev)
    if (!next.delete(key)) next.add(key)
    return next
  }), [])
  const fits = columnsFor(width || 1152, sort.key).join(' ')
  const cols = useMemo(() => fits.split(' '), [fits])
  const typical = useMemo(() => typicalOf(ctx.lib), [ctx.lib])
  const header = headerOf(ctx.prefs)
  const dir = sortDir(sort)
  // Selecting all takes the candidates: a protected title is picked by hand.
  const cands = rows.filter(g => g.pile === 'candidate').map(g => g.key)
  const every = cands.length > 0 && cands.every(k => selected.has(k))
  const row = g => (
    <Row key={g.key} g={g} rank={ranks.get(g.key)} cols={cols} ctx={ctx} checked={selected.has(g.key)} open={open.has(g.key)}
      since={leaving?.since(g) || null} stays={leaving ? leaving.keeps(g) : false} onToggle={onToggle} onOpen={onOpen} />
  )
  return (
    <div ref={box} role="table" aria-label="Titles" data-prune-table style={{ ...CARD, overflow: 'hidden' }}>
      <div role="row" style={{ display: 'grid', gridTemplateColumns: gridOf(cols), height: 34, alignItems: 'stretch', background: 'var(--surface2)' }}>
        {cols.map(k => (k === 'pick' ? (
          <div key={k} role="columnheader" aria-label="Select" title={cands.length ? 'Select every candidate shown' : undefined}
            style={{ display: 'flex', alignItems: 'center', justifyContent: 'flex-end' }}>
            {cands.length > 0 && <Checkbox checked={every} indeterminate={!every && cands.some(c => selected.has(c))} onChange={() => onToggle(cands)} />}
          </div>
        ) : (
          <div key={k} role="columnheader" data-prune-sort={k} aria-sort={sort.key !== k || !dir ? 'none' : dir === 'asc' ? 'ascending' : 'descending'}>
            <SortHeader label={header[k][0]} title={header[k][1]} active={sort.key === k} dir={dir} onClick={() => onSort(k)}
              pad={8} align={LEFT.has(k) ? 'flex-start' : 'flex-end'} />
          </div>
        )))}
      </div>
      {typical && <TypicalRow typical={typical} cols={cols} />}
      {pinned.length > 0 && (
        <>
          <Strip><b style={{ color: 'var(--text)' }}>Selected</b> and not in the list below as it's searched, filtered and sorted now</Strip>
          {pinned.map(row)}
          <Strip>{rows.length ? 'The list' : 'Nothing else in the list'}</Strip>
        </>
      )}
      {rows.map(row)}
      {!rows.length && empty && <div style={{ borderTop: '1px solid var(--border)', padding: '26px 18px', textAlign: 'center', fontSize: 'var(--font-base)', color: 'var(--text-dim)' }}>{empty}</div>}
    </div>
  )
}

// ── Which titles it lists ────────────────────────────────────────────────────

// While a search is on it looks in every pile, so the track shows All and waits.
export function PileTrack({ value, onChange, counts, freed, searching }) {
  const n = k => <span style={{ ...DETAIL, fontFamily: 'var(--mono)' }}>{counts[k].toLocaleString()}</span>
  const option = (v, label, color) => ({ value: v, label: <>{label} {n(v)}</>, icon: color && <Dot color={color} /> })
  return (
    <div data-prune-piles style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: '6px 14px' }}>
      <Segmented size="lg" label="Titles to list" value={searching ? 'all' : value} onChange={onChange} disabled={searching}
        options={[option('candidate', 'Candidates', ACCENT), option('protected', 'Protected', 'var(--green)'),
          option('unknown', 'Unknown', 'var(--text-dim)'), option('all', 'All')]} />
      <span style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)' }}>
        Candidates could free <span style={{ fontFamily: 'var(--mono)', color: 'var(--text)' }}>{formatBytes(freed)}</span>
      </span>
    </div>
  )
}

export const BAR_NOTE = `A bar is how much of your library the title is further out than, so a longer one is more reason to prune. The furthest ${FAR_OUT}% are bold, with a cyan bar. Open a row to see why it's where it is.`
