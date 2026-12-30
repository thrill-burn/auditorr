import React, { useState, useEffect, useCallback, useRef } from 'react'
import { createPortal } from 'react-dom'
import { api } from '../../api'
import { formatBytes } from '../../utils'
import { useToast } from '../Toast'
import { WATCH_ACTIVE, watchColor, watchPercent } from '../ImportProgress'
import {
  WorkflowPage, WorkflowHeader, WorkflowError, WorkflowWarning, ArrErrorsWarning, WorkflowCrossLink,
  Checkbox, Spinner, SpinKeyframes, Button, Disclosure, QualityChip, MatchChips, MONO_TITLE, tint,
  regKey, RegistrationWarning, SearchInput, RadioMark, PickRow, PickList, PickName,
  ActionBar, SectionHeading,
} from './shared'
import {
  pickState, startSelection, needsChoice, allDecided, seedsOf, swapAction, sameNameOutside, pmTrackerAbsent,
} from './trumpRules'

const ACCENT = 'var(--green)'

// Compact seeding duration — days are the unit that matters for hit-and-run
function formatDuration(secs) {
  if (secs == null) return null
  const d = secs / 86400
  if (d >= 1) return `${d >= 10 ? Math.round(d) : d.toFixed(1)}d`
  const h = secs / 3600
  if (h >= 1) return `${Math.round(h)}h`
  return `${Math.max(1, Math.round(secs / 60))}m`
}

const SAMPLE_PM = `The following torrent(s) have been trumped

    The General 1926 2160p UHD BluRay TrueHD 7.1 Atmos HDR x265-HQMUX

and will be replaced by
The General 1926 2160p UHD BluRay TrueHD 7.1 Atmos DV HDR x265-RandomBytes.

Reason: DV/HDR replacing HDR`

// One confirmation is one operation (S09): the server records this id before it
// acts, refuses a second request carrying it while the first runs, and replays
// the first one's answer afterwards rather than grabbing again. `randomUUID` is
// missing outside a secure context, which a LAN install over http is.
const newOperationId = () => (
  (typeof crypto !== 'undefined' && crypto.randomUUID ? crypto.randomUUID()
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`)
).replace(/[^A-Za-z0-9_-]/g, '').slice(0, 64)

// The tracker picker's last option. A trump happens on one tracker, so naming it
// is part of the PM; one Sonarr/Radarr doesn't know can still have its torrents
// removed, with nothing pre-selected to grab.
const UNLISTED = '?'

const plural = (n, word) => `${n} ${word}${n !== 1 ? 's' : ''}`
const prose = { fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.6 }
const card = {
  background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)',
  boxShadow: 'var(--elev-1)', padding: '20px 22px',
}

// ── Plan scaffold ─────────────────────────────────────────────────────────────
// One half of the swap: what goes, or what comes. Its button changes it in place.
function PlanSection({ title, meta: readout, action, first, children }) {
  return (
    <section style={{
      display: 'flex', flexDirection: 'column', gap: 10,
      ...(first ? null : { borderTop: '1px solid var(--border)', marginTop: 20, paddingTop: 20 }),
    }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, minHeight: 'var(--control-h)' }}>
        <div style={{ flex: 1, minWidth: 0 }}><SectionHeading title={title} meta={readout} /></div>
        {action}
      </div>
      {children}
    </section>
  )
}

function Working({ children }) {
  return <div style={{ ...prose, display: 'flex', alignItems: 'center', gap: 8 }}><Spinner size={10} /> {children}</div>
}

function Field({ label, value, onChange, mono, disabled }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: 4, flex: 1, minWidth: 0 }}>
      <span style={{ fontSize: 'var(--font-sm)', color: 'var(--text-dim)' }}>{label}</span>
      <input
        value={value} onChange={e => onChange(e.target.value)} disabled={disabled}
        style={{
          padding: '7px 10px', borderRadius: 'var(--r)', border: '1px solid var(--border2)',
          background: 'var(--surface2)', color: 'var(--text)',
          fontFamily: mono ? 'var(--mono)' : 'inherit', fontSize: 'var(--font-base)',
        }}
      />
    </label>
  )
}

// ── Match feedback ────────────────────────────────────────────────────────────
// Hue as text only (never a fill): green agrees with the PM, red differs, amber
// is a partial title overlap. Lets the user see at a glance exactly why a
// candidate ranks where it does before committing to a delete or a grab.
// (`MatchChips` is shared with Backfill, which asks size/quality/HDR.)
const MATCH_FIELDS = [['year', 'YR'], ['res', 'RES'], ['source', 'SRC'], ['audio', 'AUD'], ['hdr', 'HDR'], ['group', 'GRP']]

// `null` is a release the title gate turned away — still listed (TR19), with
// no score to rank it by.
function ScoreBadge({ score }) {
  const style = { fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', fontWeight: 700, flexShrink: 0, width: 34, textAlign: 'right' }
  if (score == null) return <span title="Shares too few title words with the new release to score" style={{ ...style, color: 'var(--text-dim)' }}>—</span>
  const pct = Math.round(score * 100)
  const color = score >= 0.8 ? 'var(--green)' : score >= 0.5 ? 'var(--text-dim)' : 'var(--red)'
  return <span style={{ ...style, color }}>{pct}%</span>
}

const meta = { fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }

// A selectable candidate row — works for both client torrents (name/tracker) and
// arr releases (title/indexer/seeders/quality). The name has the row's width to
// itself and the readouts sit under it: on one line, the chips squeezed a
// release name into a column a dozen characters wide.
function CandidateRow({ cand, selected, onSelect }) {
  const name = cand.name || cand.title || ''
  const sub  = cand.tracker || cand.indexer || ''
  return (
    <PickRow on={selected} onPick={onSelect} color={ACCENT} aside={<ScoreBadge score={cand.match_score} />}>
      <PickName name={name} />
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginTop: 4 }}>
        {cand.quality_name && <QualityChip label={cand.quality_name} hdr={cand.hdr} />}
        <MatchChips match={cand.match} fields={MATCH_FIELDS} />
        {sub && <span style={{ ...meta, color: cand.pm_tracker ? ACCENT : 'var(--text-dim)' }}>{sub}</span>}
        {cand.seeders != null && <span style={{ ...meta, color: cand.seeders > 0 ? 'var(--green)' : 'var(--red)' }}>{cand.seeders}S</span>}
        <span style={meta}>{formatBytes(cand.size)}</span>
      </div>
    </PickRow>
  )
}

function NoneRow({ selected, onSelect, label }) {
  return (
    <div onClick={onSelect} style={{
      display: 'flex', alignItems: 'center', gap: 10, padding: '7px 12px', cursor: 'pointer',
      background: selected ? 'var(--surface3)' : 'transparent',
      borderLeft: `2px solid ${selected ? 'var(--text-dim)' : 'transparent'}`,
    }}>
      <RadioMark on={selected} color="var(--text-dim)" />
      <span style={{ fontSize: 'var(--font-md)', color: 'var(--text-dim)' }}>{label}</span>
    </div>
  )
}

// ── The release to grab ───────────────────────────────────────────────────────
// The exact release on the tracker that sent the PM is what the user means to
// grab, so it is not a row in a list: it is the answer, stated. Nothing on
// another tracker is ever this card (TR31).
function RecommendedRelease({ cand, selected, onSelect, indexer }) {
  return (
    <div onClick={onSelect} style={{
      cursor: 'pointer', borderRadius: 'var(--rl)', padding: '14px 16px',
      background: selected ? tint(ACCENT, 5) : 'var(--surface2)',
      border: `1px solid ${selected ? ACCENT : 'var(--border2)'}`,
      boxShadow: 'var(--elev-1)',
    }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8 }}>
        <RadioMark on={selected} color={ACCENT} size={14} />
        <span style={{ fontSize: 'var(--font-md)', fontWeight: 700, color: 'var(--text)' }}>Grab this one</span>
        <span style={{ fontSize: 'var(--font-sm)', color: ACCENT }}>· on {indexer}, the tracker that sent the PM</span>
      </div>
      <div style={{ ...MONO_TITLE, lineHeight: 1.45, overflowWrap: 'anywhere', marginBottom: 8 }}>
        {cand.title}
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        {cand.quality_name && <QualityChip label={cand.quality_name} hdr={cand.hdr} />}
        <MatchChips match={cand.match} fields={MATCH_FIELDS} />
        {cand.indexer && <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: cand.pm_tracker ? ACCENT : 'var(--text-dim)' }}>{cand.indexer}</span>}
        {cand.seeders != null && <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: cand.seeders > 0 ? 'var(--green)' : 'var(--red)' }}>{cand.seeders} seeders</span>}
        <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }}>{formatBytes(cand.size)}</span>
      </div>
    </div>
  )
}

// Every candidate the server returned, in its order — the PM's tracker first,
// then the rest, then the tail the server flags: a release named like one being
// removed (TR19), or a torrent named like the replacement (TR20). A tracker
// spells names its own way, so the one the user came for can score as a near
// match or not at all — it has to be reachable anyway. `chosenKey` is `null` for
// the "none" row and `undefined` while nothing has been chosen.
const LIST_HEADER = {
  ...meta, fontFamily: 'var(--sans)', position: 'sticky', top: 0, zIndex: 1, padding: '6px 12px',
  background: 'var(--surface2)', borderBottom: '1px solid var(--border)',
}

function CandidateList({ label, rows, keyOf, chosenKey, onChoose, indexer, othersLabel, isTail, tailLabel, noneLabel, filterLabel }) {
  const [filter, setFilter] = useState('')
  const q = filter.trim().toLowerCase()
  const text = r => `${r.name || r.title || ''} ${r.tracker || r.indexer || ''}`.toLowerCase()
  const shown = q ? rows.filter(r => text(r).includes(q)) : rows
  const live = shown.filter(r => !isTail(r))
  const sections = [
    ...(indexer
      ? [[`on ${indexer}`, live.filter(r => r.pm_tracker)], [othersLabel, live.filter(r => !r.pm_tracker)]]
      : [[null, live]]),
    [tailLabel, shown.filter(isTail)],
  ].filter(([, rs]) => rs.length)
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      {rows.length > 8 && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <SearchInput value={filter} onChange={setFilter} placeholder={filterLabel} width={280} mono />
          {q && <span style={meta}>{shown.length} of {rows.length}</span>}
        </div>
      )}
      <PickList label={label} footer={noneLabel && (
        <NoneRow label={noneLabel}
          selected={chosenKey === null}
          onSelect={() => onChoose(null)} />
      )}>
        {sections.map(([heading, rs]) => (
          <React.Fragment key={heading || 'all'}>
            {heading && <div style={LIST_HEADER}>{heading} · {rs.length}</div>}
            {rs.map(r => (
              <CandidateRow key={keyOf(r)} cand={r}
                selected={chosenKey != null && chosenKey === keyOf(r)}
                onSelect={() => onChoose(r)} />
            ))}
          </React.Fragment>
        ))}
        {q && !shown.length && (
          <div style={{ padding: '8px 12px', fontSize: 'var(--font-base)', color: 'var(--text-dim)', borderBottom: '1px solid var(--border)' }}>
            Nothing matches “{filter.trim()}”.
          </div>
        )}
      </PickList>
    </div>
  )
}

// The picker says why the selected torrent is not the first one listed: a confident
// match elsewhere beat everything on the PM's tracker, and it is the safer seed
// to expand (TR20).
function PickNote({ pick, chosenKey, indexer }) {
  const auto = pick.candidates.find(c => regKey(c) === pick.auto)
  const onPm = pick.candidates.filter(c => c.pm_tracker && !c.replacement).length
  if (!indexer || !auto || auto.pm_tracker || !onPm || chosenKey !== pick.auto) return null
  return (
    <div style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.6 }}>
      Nothing on {indexer} matches this name as closely as the torrent on {auto.tracker || 'another tracker'}, so that one is
      selected. {indexer}’s {onPm} torrent{onPm !== 1 ? 's are' : ' is'} listed first — a tracker often names a torrent its own way, so check {onPm !== 1 ? 'them' : 'it'}.
    </div>
  )
}

// What the plan says when nothing is pre-selected: only the exact name on the
// PM's tracker ever is. That tracker listing nothing means the tracker or the
// name is wrong, since the trump happened there; listing other names, it is
// often its own spelling of this one.
function NoExactMatch({ search, candidates, indexer, service }) {
  const n = candidates.length
  const onPm = candidates.filter(c => c.pm_tracker && !c.trumped).length
  const elsewhere = candidates.find(c => c.exact && !c.pm_tracker)
  let text
  if (!n) text = `${service} returned no releases for this title.`
  else if (!indexer) text = `Without the tracker that sent the PM, auditorr can’t tell which of these ${plural(n, 'release')} answers it. Pick one, closest first.`
  else if (onPm) text = `${indexer} doesn’t list the exact new name. It has ${plural(onPm, 'other release')} of this title, listed first: a tracker often spells a name its own way, so check ${onPm !== 1 ? 'them' : 'it'} and pick one.`
  else text = `${indexer} doesn’t list this release. A trump happens on one tracker, so check that ${indexer} sent this PM and that the new name above is right.`
  const line = (
    <>
      {text}
      {elsewhere && indexer && <> The exact name is on {elsewhere.indexer || 'another indexer'}.</>}
      {search.fallback_url && <> Or grab it manually in <a href={search.fallback_url} target="_blank" rel="noopener noreferrer" style={{ color: ACCENT }}>{service} ↗</a>.</>}
    </>
  )
  return indexer && !onPm ? <WorkflowWarning>{line}</WorkflowWarning> : <div style={prose}>{line}</div>
}

// ── The group being removed ───────────────────────────────────────────────────
// `hardlinked` is the most important column here: it is the only thing between
// "remove with files" and destroying the only copy. `null` is an unknown and
// never renders as a tick.
const LINK_STATE = {
  true:  { mark: '✓ linked', color: 'var(--green)', title: 'Every file of this torrent has a link outside this group — normally your library copy. Removing the group leaves that copy in place.' },
  false: { mark: '✗ only copy', color: 'var(--red)', title: 'Nothing outside this group links to at least one of these files. Removing the group destroys it.' },
  null:  { mark: '? unchecked', color: 'var(--yellow)', title: 'auditorr could not check these files — the path is not visible inside the container, or the torrent path mapping does not cover it. That is not the same as safe.' },
}

const HEALTH = {
  unregistered: { text: 'unregistered', color: 'var(--red)' },
  not_working:  { text: 'not responding', color: 'var(--yellow)' },
  working:      { text: 'working', color: 'var(--text-dim)' },
}

const cell = { fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', flexShrink: 0 }
// A header, a link state or a tracker's health: words in the same cell size.
const wordCell = { ...cell, fontFamily: 'var(--sans)' }

function GroupTable({ torrents }) {
  const showInstance = torrents.some(t => t.instance_name)
  return (
    <div style={{ border: '1px solid var(--border)', borderRadius: 8, overflow: 'hidden' }}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, padding: '6px 12px', borderBottom: '1px solid var(--border)', background: 'var(--surface2)' }}>
        <span style={{ ...wordCell, width: 84 }}>library link</span>
        <span style={{ ...wordCell, flex: 1, minWidth: 0 }}>torrent</span>
        <span style={{ ...wordCell, width: 150, textAlign: 'right' }}>tracker</span>
        <span style={{ ...wordCell, width: 64, textAlign: 'right' }}>size</span>
        <span style={{ ...wordCell, width: 96, textAlign: 'right' }}>seeded · up</span>
      </div>
      {torrents.map(t => {
        const link = LINK_STATE[String(t.hardlinked ?? null)]
        const health = HEALTH[t.tracker_health]
        return (
          <div key={regKey(t)} style={{ display: 'flex', alignItems: 'flex-start', gap: 10, padding: '8px 12px', borderBottom: '1px solid var(--border)' }}>
            <span title={t.hardlinked === false && t.only_copy_bytes ? `${link.title} (${formatBytes(t.only_copy_bytes)})` : link.title}
              style={{ ...wordCell, width: 84, fontSize: 'var(--font-sm)', fontWeight: 700, color: link.color }}>
              {link.mark}
            </span>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ ...MONO_TITLE, lineHeight: 1.45, overflowWrap: 'anywhere' }}>{t.name}</div>
              <div style={{ display: 'flex', gap: 10, marginTop: 2, flexWrap: 'wrap' }}>
                <span title={t.hash} style={cell}>hash {String(t.hash).slice(0, 12)}…</span>
                {showInstance && t.instance_name && <span style={cell}>on {t.instance_name}</span>}
              </div>
            </div>
            <div style={{ width: 150, textAlign: 'right', flexShrink: 0 }}>
              <div style={{ ...cell, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', color: t.pm_tracker ? ACCENT : 'var(--text-dim)' }}>{t.tracker || <span style={{ fontFamily: 'var(--sans)' }}>no tracker</span>}</div>
              {/* The tracker already dropping this registration is it agreeing, in
                  the client, that the PM is real (TR12). */}
              {health && (
                <div title={t.tracker_msg || undefined} style={{ ...wordCell, color: health.color, marginTop: 2 }}>
                  {health.text}{t.tracker_health === 'unregistered' ? ' ✓ trumped' : ''}
                </div>
              )}
            </div>
            <span style={{ ...cell, width: 64, textAlign: 'right', fontSize: 'var(--font-sm)' }}>{formatBytes(t.size)}</span>
            <div style={{ width: 96, textAlign: 'right', flexShrink: 0 }}>
              <div style={cell}>{t.seeding_time != null ? formatDuration(t.seeding_time) : '—'}</div>
              <div style={{ ...cell, marginTop: 2, color: t.uploaded > 0 ? 'var(--green)' : 'var(--text-dim)' }}>{t.uploaded != null ? `↑ ${formatBytes(t.uploaded)}` : '—'}</div>
            </div>
          </div>
        )
      })}
    </div>
  )
}

// The group could not be established completely. Same idiom as Backfill's and
// Triage's unreachable-arr warning: an unexplained gap is not an acceptable way
// to report one, and here the gap is a torrent that would break.
function PartialWarning({ group, ack, onAck }) {
  if (!group?.partial) return null
  const reasons = []
  if (group.unknown_listings) reasons.push(`${group.unknown_listings} torrent${group.unknown_listings !== 1 ? 's' : ''} that could share these files did not return a file list`)
  if (group.prefilter?.bounded) reasons.push(`the search for cross-seeds was narrowed to exact-size matches (${group.prefilter.widened} near neighbours, over the ${group.prefilter.bound} limit)`)
  return (
    <WorkflowWarning>
      <div style={{ fontWeight: 600, marginBottom: 4 }}>This group may be incomplete</div>
      <div>
        {reasons.join('; ')}. A cross-seed missing from this list still points at these files, and removing the group
        with its files would break it. Retrying often resolves a timed-out listing.
      </div>
      <label onClick={onAck} style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 8, cursor: 'pointer', color: 'var(--text)' }}>
        <Checkbox checked={ack} onChange={onAck} />
        <span>I understand a cross-seed may be missing, and want to remove this group anyway</span>
      </label>
    </WorkflowWarning>
  )
}

function OnlyCopyModal({ info, clientName, busy, onCancel, onConfirm }) {
  useEffect(() => {
    const onKey = e => { if (e.key === 'Escape') onCancel() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onCancel])

  const bytes = formatBytes(info.only_copy_bytes || 0)
  // Portal to <body>, as ConfirmDeleteModal does: the page's fade-in leaves a
  // transform that would make position:fixed resolve against the page.
  return createPortal(
    <div onClick={onCancel} style={{ position: 'fixed', inset: 0, zIndex: 200, display: 'flex', alignItems: 'center', justifyContent: 'center', background: 'rgba(0,0,0,0.55)' }}>
      <div onClick={e => e.stopPropagation()} style={{
        width: 'min(560px, calc(100vw - 48px))', maxHeight: 'calc(100vh - 96px)', display: 'flex', flexDirection: 'column',
        background: 'var(--surface)', border: '1px solid var(--border2)', borderRadius: 12, boxShadow: '0 16px 60px rgba(0,0,0,0.5)',
      }}>
        <div style={{ padding: '18px 20px 0' }}>
          <div style={{ fontSize: 'var(--font-lg)', fontWeight: 700, color: 'var(--red)' }}>This destroys the only copy of {bytes}</div>
          <p style={{ fontSize: 'var(--font-base)', color: 'var(--text)', lineHeight: 1.6, margin: '10px 0 0' }}>
            Nothing outside this group links to <b>{info.only_copy_files} file{info.only_copy_files !== 1 ? 's' : ''}</b> ({bytes}) —
            no library copy, no other cross-seed. Removing the group from {clientName} with its files deletes them for good.
            The replacement grab downloads a <b>different</b> release; it does not bring these back.
          </p>
          <p style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', margin: '8px 0 0', lineHeight: 1.5 }}>
            Usually this means the trumped release was never imported, was imported by copy, or has since been upgraded in
            Sonarr/Radarr. If you want to keep it, cancel and use <b>Grab only</b>.
          </p>
        </div>
        <div style={{ margin: '14px 20px 0', border: '1px solid var(--border)', borderRadius: 8, overflowY: 'auto', flex: '0 1 auto' }}>
          {(info.torrents || []).map(t => (
            <div key={regKey(t)} style={{ display: 'flex', alignItems: 'baseline', gap: 10, padding: '6px 12px', borderBottom: '1px solid var(--border)' }}>
              <span style={{ ...MONO_TITLE, flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{t.name}</span>
              <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--red)', flexShrink: 0 }}>{formatBytes(t.only_copy_bytes || 0)}</span>
            </div>
          ))}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '14px 20px 18px' }}>
          <span style={{ flex: 1 }} />
          <Button onClick={onCancel} disabled={busy}>Cancel</Button>
          <Button variant="danger" onClick={onConfirm} disabled={busy}>
            {busy ? 'Removing…' : `Remove and destroy ${bytes}`}
          </Button>
        </div>
      </div>
    </div>,
    document.body
  )
}

function LinkSummary({ group }) {
  const t = group.torrents
  const lc = group.link_check || {}
  if (t.some(m => m.hardlinked === false)) {
    return (
      <div style={{ fontSize: 'var(--font-base)', color: 'var(--red)', lineHeight: 1.6 }}>
        <b>{lc.only_copy_files} file{lc.only_copy_files !== 1 ? 's' : ''} ({formatBytes(lc.only_copy_bytes || 0)})</b> ha{lc.only_copy_files !== 1 ? 've' : 's'} no
        link anywhere outside this group — removing it destroys the only copy.
      </div>
    )
  }
  if (t.some(m => m.hardlinked == null)) {
    return (
      <div style={{ fontSize: 'var(--font-base)', color: 'var(--yellow)', lineHeight: 1.6 }}>
        auditorr could not check {lc.unchecked_files || 'some'} file{lc.unchecked_files !== 1 ? 's' : ''} — make sure your library holds a copy before removing.
      </div>
    )
  }
  return (
    <div style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.6 }}>
      Every file has a link outside this group — normally your library copy — so it survives until Sonarr/Radarr imports the replacement.
    </div>
  )
}

export default function Trumped({ onNavigate, initialOldTitle, triageDeadSeeds, onTriageGone }) {
  const toast = useToast()

  // Arriving from a Triage dead seed pre-fills the trumped release (TR16).
  const [pmText, setPmText]       = useState('')
  const [oldTitles, setOldTitles] = useState(() => (initialOldTitle ? [initialOldTitle] : []))
  const [newTitle, setNewTitle]   = useState('')
  const [parsed, setParsed]       = useState(!!initialOldTitle)

  const [indexers, setIndexers] = useState([])
  const [tracker, setTracker]   = useState('')     // '' until picked, UNLISTED, or an indexer's name
  const indexer = tracker === UNLISTED ? '' : tracker

  const [picks, setPicks]       = useState(null)   // phase 1: [{title, auto, candidates:[…]}]
  const [held, setHeld]         = useState([])     // the replacement, where the client already has it
  const [selected, setSelected] = useState([])     // per pick: a registration key, null (none) or undefined
  const [choosing, setChoosing] = useState(null)   // 'needed' | 'change' while the torrent picker is open
  const [group, setGroup]       = useState(null)   // phase 2 response + the selection it came from; no torrents when there are none
  const [ackPartial, setAckPartial] = useState(false)
  const [search, setSearch]     = useState(null)   // search_release response, or {failed, error, …}
  const [conflict, setConflict] = useState(null)   // 409 arr_item_conflict payload
  // The release to grab, `null` for "don't grab", `undefined` while undecided.
  const [choice, setChoice]     = useState(undefined)
  const [showOthers, setShowOthers] = useState(false)
  const [clientDeleteAllowed, setClientDeleteAllowed] = useState(false)
  const [clientName, setClientName] = useState('the client')

  const [busy, setBusy]       = useState(null)   // 'find'|'group'|'search'|'execute'
  const [error, setError]     = useState(null)
  // A 409 `registration_ambiguous` (S05): a torrent registered on more than one
  // instance, which the server will not pick between on the user's behalf.
  const [ambiguity, setAmbiguity] = useState(null)
  const [result, setResult]   = useState(null)
  const [onlyCopy, setOnlyCopy] = useState(null) // info for the second confirmation
  const [queued, setQueued]   = useState(null)   // 409 already_queued
  const [watch, setWatch]     = useState(null)   // {status, message} of the import watch

  const mountedRef   = useRef(true)
  const watchPollRef = useRef(null)
  const operationRef = useRef(null)   // this confirmation's operation id (S09)
  const runRef       = useRef(0)      // the newest run; an answer for an older one is dropped
  const pmRef        = useRef(null)   // the PM's textarea
  const focusPmRef   = useRef(false)  // set by "Trump another": focus it once it mounts
  useEffect(() => () => { mountedRef.current = false; clearTimeout(watchPollRef.current) }, [])

  useEffect(() => {
    api.workflowIndexers().then(d => setIndexers(d.indexers || d || [])).catch(() => {})
    api.getConfig().then(cfg => {
      setClientDeleteAllowed(!!cfg.ALLOW_CLIENT_DELETE)
      setClientName(cfg.TORRENT_SOURCE === 'qui' ? 'qui' : 'qBittorrent')
    }).catch(() => {})
  }, [])

  // Everything found so far, dropped. Called where it goes stale (a new run, an
  // edited title or tracker: TR14) rather than from an effect watching those
  // values: an effect runs after the render, so an answer landing first was
  // thrown away with the old plan (TR27, TR28). Numbering the runs is what drops
  // an answer to something since edited. The operation id goes too: it belongs to
  // one confirmation, and the server would replay that one's answer to the next.
  const dropPlan = () => {
    setPicks(null); setHeld([]); setSelected([]); setChoosing(null); setGroup(null); setAckPartial(false)
    setSearch(null); setConflict(null); setChoice(undefined); setQueued(null); setOnlyCopy(null); setAmbiguity(null)
    operationRef.current = null
    return ++runRef.current
  }
  const edit = set => value => { dropPlan(); setBusy(null); setError(null); set(value) }

  const reset = () => {
    dropPlan()
    setPmText(''); setOldTitles([]); setNewTitle(''); setParsed(false); setTracker('')
    setBusy(null); setError(null); setResult(null); setWatch(null); clearTimeout(watchPollRef.current)
  }

  // The same reset from the foot of the page, where a finished swap leaves the
  // user, so a run of PMs doesn't mean scrolling back to the header each time.
  // The import panel keeps following the last grab.
  const trumpAnother = () => { focusPmRef.current = true; reset() }
  useEffect(() => {
    if (parsed || !focusPmRef.current || !pmRef.current) return
    focusPmRef.current = false
    pmRef.current.focus({ preventScroll: true })
    pmRef.current.scrollIntoView({ behavior: 'smooth', block: 'center' })
  }, [parsed])

  // ── The run (TR31) ──────────────────────────────────────────────────────────
  // One click: read the PM, find its torrents, expand their cross-seeds, search
  // for the replacement. None of it changes anything, so it stops only for a
  // question it can't answer: names the PM didn't give, or a torrent whose name
  // isn't the PM's. Each stage is handed what the last one found, since this
  // render's state doesn't hold it yet.
  const handleFind = async () => {
    const run = dropPlan()
    setBusy('find'); setError(null)
    let olds = oldTitles, next = newTitle
    if (!parsed) {
      let problem = null
      try {
        const r = await api.trumpParse(pmText)
        olds = r.old_titles || []; next = r.new_title || ''
        if (!olds.length) problem = 'No trumped release found in that PM. Fill it in, then search.'
        else if (!next) problem = 'No replacement release found in that PM. Fill it in, then search.'
      } catch (e) {
        // Parse failure: drop into manual entry rather than blocking
        olds = []; next = ''; problem = e.message
      }
      if (run !== runRef.current) return
      setOldTitles(olds); setNewTitle(next); setParsed(true)
      if (problem) {
        toast(problem, 'info')
        setBusy(null)
        return
      }
    }
    const input = { olds: olds.map(t => t.trim()).filter(Boolean), next: next.trim(), indexer }
    try {
      // The new title keeps a replacement already in the client from being
      // suggested for deletion (TR20).
      const r = await api.trumpResolveGroup(input.olds, null, input.indexer, input.next)
      if (run !== runRef.current) return
      const found = r.picks || [], have = r.replacement_held || []
      const start = startSelection(found, have)
      setPicks(found); setHeld(have); setSelected(start)
      if (needsChoice(found, have)) {
        setChoosing('needed'); setBusy(null)
        return
      }
      await resolveGroup(run, input, start, have)
    } catch (e) {
      if (run !== runRef.current) return
      setError(e.message); setBusy(null)
    }
  }

  // Phase 2 — the chosen torrents' full cross-seed group, then the replacement.
  // No torrents at all is an answer too: there is nothing to remove, and the
  // replacement can still be grabbed.
  const resolveGroup = async (run, input, selection, have = held) => {
    const seeds = seedsOf(selection)
    setChoosing(null); setGroup(null); setAckPartial(false); setSearch(null); setConflict(null)
    setChoice(undefined); setQueued(null); setAmbiguity(null)
    operationRef.current = null
    let g = { torrents: [], total_size: 0, seed_hashes: [], selection }
    if (seeds.length) {
      setBusy('group')
      try {
        // Registration keys, not bare hashes (S05): the same release on two
        // instances is two candidates, and the server refuses to guess between them.
        g = { ...await api.trumpResolveGroup(input.olds, seeds, input.indexer, input.next), seed_hashes: seeds, selection }
      } catch (e) {
        if (run !== runRef.current) return
        if (e.code === 'registration_ambiguous') setAmbiguity(e.data)
        else setError(e.message)
        setChoosing('change'); setBusy(null)
        return
      }
      if (run !== runRef.current) return
    }
    setGroup(g)
    // Already in the client on the PM's tracker: there is nothing to grab, and
    // no reason to spend an indexer search on it.
    if (have.some(h => h.pm_tracker)) {
      setChoice(null); setBusy(null)
      return
    }
    await searchRelease(run, input, g)
  }

  const searchRelease = async (run, input, g, arrItem) => {
    setBusy('search'); setSearch(null); setConflict(null); setChoice(undefined); setQueued(null)
    try {
      // The PM's names and the group's own: how the server tells the trumped
      // release, often still cached on an indexer, from its replacement.
      const removing = [...new Set([...input.olds, ...g.torrents.map(t => String(t.name || '').trim())].filter(Boolean))]
      const r = await api.trumpSearchRelease({
        new_title: input.next, indexer: input.indexer,
        group_paths: [...new Set(g.torrents.flatMap(t => t.paths || []))],
        arr_item: arrItem || undefined, old_titles: removing,
      })
      if (run !== runRef.current) return
      setSearch(r)
      // Only the exact release on the PM's tracker is pre-selected. Anything
      // else is offered, never chosen for the user.
      setChoice(r.release || undefined)
      setShowOthers(!r.release)
    } catch (e) {
      if (run !== runRef.current) return
      if (e.code === 'arr_item_conflict') setConflict(e.data)
      else setSearch({ failed: true, error: e.message, candidates: [], fallback_url: e.data?.fallback_url, arr_errors: e.data?.arr_errors || [] })
    }
    setBusy(null)
  }

  const input = () => ({ olds: oldTitles.map(t => t.trim()).filter(Boolean), next: newTitle.trim(), indexer })
  const searchAgain = arrItem => searchRelease(runRef.current, input(), group, arrItem)
  const useSelected = () => {
    // Changed back to what the plan already holds: nothing to ask again.
    if (group && seedsOf(selected).join() === group.seed_hashes.join()) { setChoosing(null); return }
    setError(null)
    resolveGroup(runRef.current, input(), selected)
  }
  const cancelChange = () => {
    setSelected(group.selection)
    setChoosing(null)
  }

  // Follow the grab into the library — the same watch, status poll and
  // bottom-right panel Backfill uses.
  const followImport = useCallback((jobId) => {
    window.dispatchEvent(new CustomEvent('auditorr:import_started'))
    setWatch({ status: 'queued', message: 'Queued — waiting for download client' })
    const poll = async () => {
      try {
        const data = await api.watchImportStatus(jobId)
        if (!mountedRef.current) return
        setWatch({ status: data.status, message: data.message, progress: data.progress ?? null })
        if (WATCH_ACTIVE.includes(data.status)) watchPollRef.current = setTimeout(poll, 3000)
      } catch (_) {}
    }
    poll()
  }, [])

  const handleExecute = async ({ remove, ackOnlyCopy = false, force = false }) => {
    setBusy('execute'); setError(null); setQueued(null)
    // Minted on the confirmation and kept until an answer arrives, so a retry of
    // a request whose answer never came resends it rather than grabbing twice.
    if (!operationRef.current) operationRef.current = newOperationId()
    try {
      const r = await api.trumpExecute({
        operation_id: operationRef.current,
        hashes: remove ? group.torrents.map(t => ({ hash: t.hash, instance_id: t.instance_id })) : [],
        seed_hashes: remove ? group.seed_hashes : undefined,
        acknowledge_partial: remove && ackPartial,
        acknowledge_only_copy: remove && ackOnlyCopy,
        release: choice ? { guid: choice.guid, indexer_id: choice.indexer_id, title: choice.title,
                            info_hash: choice.info_hash || undefined } : null,
        service: search?.service,
        connection_id: search?.connection_id,
        arr_id: search?.arr_id,
        arr_title: search?.arr_title,
        library_file_ids: search?.library_file_ids || [],
        force: force || undefined,
      })
      operationRef.current = null
      setResult(r)
      // The trumped release may be a dead seed Triage counts, until a scan.
      if (r.triage_gone?.length) onTriageGone?.(r.triage_gone)
      setOnlyCopy(null)
      if (r.watch_job_id) followImport(r.watch_job_id)
      const parts = []
      if (r.grabbed === true) parts.push('Grabbed the replacement')
      if (r.grabbed === false) parts.push(`The grab failed (${r.grab_error}) — nothing was removed`)
      if (r.removed) parts.push(`removed ${plural(r.removed, 'torrent')}`)
      if (r.removal_error) parts.push('but the old torrents are still in your client')
      // `removed` counts what left the client; a removal it can't confirm
      // fails its stage without an error (TR22).
      const unconfirmed = !r.removal_error &&
        (r.stages || []).some(s => s.stage === 'remove' && s.status === 'failed')
      if (unconfirmed) parts.push(`but ${r.requested - r.removed} could not be confirmed gone`)
      toast(parts.join(' and ') || 'Done',
            r.grabbed === false || r.removal_error || unconfirmed ? 'error' : 'success')
    } catch (e) {
      // An answer arrived, whatever it said, so this confirmation is spent: the
      // next attempt is a new operation. Only a request that got no answer at
      // all keeps its id, which is what makes a retry safe.
      if (e.data) operationRef.current = null
      if (e.code === 'registration_ambiguous') {
        setOnlyCopy(null); setAmbiguity(e.data)
      } else if (e.code === 'only_copy') {
        setOnlyCopy({ ...e.data, force })
      } else if (e.code === 'group_changed') {
        // Shown again as it is now, for a new confirmation: the message stays
        // over it, and nothing is removed until the button is pressed again.
        setOnlyCopy(null); setError(e.message)
        resolveGroup(runRef.current, input(), group.selection)
        return
      } else if (e.code === 'partial') {
        // Same group, so the search stands (TR24).
        setOnlyCopy(null)
        setGroup(g => g && { ...g, partial: true, unknown_listings: e.data?.unknown_listings, prefilter: e.data?.prefilter })
        setError(e.message)
      } else if (e.code === 'already_queued') {
        // What was already agreed to goes with it: without the only-copy answer,
        // "Grab anyway" was asked for it again, and that answer dropped `force`,
        // so the two refusals took turns for good (TR33).
        setOnlyCopy(null); setQueued({ message: e.message, remove, ackOnlyCopy })
      } else {
        setOnlyCopy(null); setError(e.message)
      }
    }
    setBusy(null)
  }

  // The button is always on screen and a refusal isn't: it lands at the top of
  // the page or under the last list, so it is brought to the reader.
  const errorRef  = useRef(null)
  const queuedRef = useRef(null)
  useEffect(() => { if (error) errorRef.current?.scrollIntoView({ block: 'nearest' }) }, [error])
  useEffect(() => { if (queued) queuedRef.current?.scrollIntoView({ block: 'center' }) }, [queued])

  const handleRemove = () => {
    const only = group.torrents.filter(t => t.hardlinked === false)
    if (only.length) {
      setOnlyCopy({
        only_copy_bytes: group.link_check?.only_copy_bytes || 0,
        only_copy_files: group.link_check?.only_copy_files || only.length,
        torrents: only,
      })
    } else {
      handleExecute({ remove: true })
    }
  }

  const candidates  = search?.candidates || []
  const recommended = search?.release ? (candidates.find(c => c.guid === search.release.guid) || search.release) : null
  const others      = candidates.filter(c => c.guid !== recommended?.guid)
  const serviceName = { radarr: 'Radarr', sonarr: 'Sonarr' }[search?.service] || 'Sonarr/Radarr'
  const locked      = busy === 'execute' || result != null
  const ready       = tracker && (parsed ? oldTitles.some(t => t.trim()) && newTitle.trim() : pmText.trim())
  const torrents    = group?.torrents || []
  const heldHere    = held.find(h => h.pm_tracker)
  const heldElse    = held.filter(h => !h.pm_tracker)
  const settled     = group != null && !choosing && busy !== 'group' && busy !== 'search' && !conflict
  const act = swapAction({ torrents, partial: group?.partial, ackPartial, canDelete: clientDeleteAllowed, choice })
  const skipped = picks ? picks.filter((_, i) => !selected[i]) : []
  const outside = group ? sameNameOutside(picks || [], torrents) : []
  const toChoose = (picks || []).map((p, i) => [p, i])
    .filter(([p]) => (choosing === 'change' ? p.candidates.length > 0 : pickState(p, held) === 'choose'))
  const settledPicks = choosing === 'needed' ? (picks || []).filter(p => pickState(p, held) === 'exact').length : 0
  const dontGrab = "Don't grab — I'll handle the replacement myself"
  const declined = choice === null

  return (
    <WorkflowPage>
      <WorkflowHeader
        title="Trumped"
        accent={ACCENT}
        blurb="Paste a trump PM and pick its tracker: auditorr finds every cross-seed of the old release and the replacement, then swaps them in one click."
        right={(parsed || picks) && <Button onClick={reset} disabled={busy === 'execute'}>↺ Start over</Button>}
      />

      <WorkflowCrossLink
        text="Missed a PM? Imported torrents your tracker has already dropped are listed as dead seeds:"
        linkLabel="Triage"
        count={triageDeadSeeds}
        onClick={() => onNavigate && onNavigate({ tab: 'triage' })}
      />

      {/* The PM and the tracker that sent it, and the click that finds everything */}
      <div style={{ ...card, display: 'flex', flexDirection: 'column', gap: 12 }}>
        <SectionHeading title="Trump PM" />
        {!parsed ? (
          <textarea
            ref={pmRef} aria-label="Trump PM"
            value={pmText} onChange={e => setPmText(e.target.value)}
            placeholder={SAMPLE_PM}
            rows={7}
            style={{
              width: '100%', boxSizing: 'border-box', padding: '10px 12px', borderRadius: 'var(--r)',
              border: '1px solid var(--border2)', background: 'var(--surface2)', color: 'var(--text)',
              fontFamily: 'var(--mono)', fontSize: 'var(--font-base)', lineHeight: 1.5, resize: 'vertical',
            }}
          />
        ) : (
          <>
            <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              <span style={{ fontSize: 'var(--font-sm)', color: 'var(--text-dim)' }}>
                Trumped (old) release{oldTitles.length > 1 ? `s — ${oldTitles.length} torrents, one per line` : ' — one per line'}
              </span>
              <textarea
                value={oldTitles.join('\n')} disabled={locked}
                onChange={e => edit(setOldTitles)(e.target.value.split('\n'))}
                rows={Math.min(Math.max(oldTitles.length, 1), 12)}
                style={{
                  width: '100%', boxSizing: 'border-box', padding: '7px 10px', borderRadius: 'var(--r)',
                  border: '1px solid var(--border2)', background: 'var(--surface2)', color: 'var(--text)',
                  fontFamily: 'var(--mono)', fontSize: 'var(--font-base)', lineHeight: 1.5, resize: 'vertical',
                }}
              />
            </label>
            <Field label="Replacement (new) release" value={newTitle} onChange={edit(setNewTitle)} disabled={locked} mono />
          </>
        )}
        <div style={{ display: 'flex', alignItems: 'flex-end', gap: 8, flexWrap: 'wrap' }}>
          <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            <span style={{ fontSize: 'var(--font-sm)', color: 'var(--text-dim)' }}>Tracker that sent it</span>
            <select
              value={tracker} onChange={e => edit(setTracker)(e.target.value)} disabled={locked}
              style={{ height: 'var(--control-h-lg)', padding: '0 10px', borderRadius: 'var(--r)', border: '1px solid var(--border2)', background: 'var(--surface2)', color: tracker ? 'var(--text)' : 'var(--text-dim)', fontSize: 'var(--font-base)', minWidth: 220 }}
            >
              <option value="" disabled>Pick a tracker…</option>
              {indexers.map(name => <option key={name} value={name}>{name}</option>)}
              <option value={UNLISTED}>Not in this list</option>
            </select>
          </label>
          {picks == null && !result && (
            <Button variant="primary" onClick={handleFind} disabled={busy != null || !ready}
              title={ready ? undefined : !tracker ? 'Pick the tracker that sent the PM' : 'Both release names are needed'}>
              {busy === 'find' ? 'Finding torrents…' : 'Find torrents & replacement →'}
            </Button>
          )}
          {!parsed && (
            <Button onClick={() => { edit(setParsed)(true) }}>
              Enter titles manually
            </Button>
          )}
        </div>
      </div>

      {error && <div ref={errorRef}><WorkflowError message={error} /></div>}
      <RegistrationWarning refusal={ambiguity} />

      {picks && (
        <div style={card}>
          {/* What goes */}
          <PlanSection first title="Removing"
            meta={torrents.length > 0 && !choosing ? `${plural(torrents.length, 'torrent')} · ${formatBytes(group.total_size)}` : null}
            action={!locked && group && !choosing && picks.some(p => p.candidates.length > 0) && (
              <Button size="sm" variant="ghost" disabled={busy != null} onClick={() => setChoosing('change')}>Change</Button>
            )}>
            {busy === 'group' && <Working>Finding cross-seeds…</Working>}

            {choosing && (
              <>
                {choosing === 'needed' && (
                  <div style={prose}>
                    No torrent in {clientName} has the exact name of {toChoose.length > 1 ? `these ${toChoose.length} releases` : 'this release'}.
                    The closest is selected, but it can be a different release of the same title, so check it.
                    {settledPicks > 0 && ` ${plural(settledPicks, 'other release')} matched exactly.`}
                  </div>
                )}
                {toChoose.map(([p, i]) => (
                  <div key={i} style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    <div style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', wordBreak: 'break-all' }}>{p.title}</div>
                    <PickNote pick={p} chosenKey={selected[i]} indexer={indexer} />
                    <CandidateList label={`Torrents for ${p.title}`} rows={p.candidates} keyOf={regKey} indexer={indexer}
                      chosenKey={selected[i]}
                      onChoose={c => setSelected(s => s.map((v, k) => (k === i ? (c ? regKey(c) : null) : v)))}
                      othersLabel="other trackers"
                      isTail={c => c.replacement} tailLabel="named more like the replacement"
                      noneLabel="None of these — skip this release"
                      filterLabel="Filter by name or tracker" />
                  </div>
                ))}
                <div style={{ display: 'flex', gap: 8 }}>
                  <Button variant="primary" onClick={useSelected} disabled={busy != null || !allDecided(selected)}>
                    {seedsOf(selected).length ? `Use ${seedsOf(selected).length !== 1 ? 'these torrents' : 'this torrent'} →` : 'Continue without removing →'}
                  </Button>
                  {group && <Button variant="ghost" onClick={cancelChange}>Cancel</Button>}
                </div>
              </>
            )}

            {group && !choosing && (torrents.length === 0 ? (
              <div style={prose}>
                {skipped.some(p => pickState(p, held) !== 'missing')
                  ? 'No torrent selected, so nothing is removed.'
                  : `${picks.length > 1 ? 'None of the trumped releases is' : 'The trumped release isn’t'} in ${clientName}, so there’s nothing to remove.`}
              </div>
            ) : (
              <>
                <LinkSummary group={group} />
                {act.sharesFiles && (
                  <WorkflowWarning>
                    The replacement is already in {clientName} on these same files, so removing the group with its files would
                    delete it. Remove the old torrents in {clientName}, keeping their files.
                  </WorkflowWarning>
                )}
                {pmTrackerAbsent(torrents, indexer) && (
                  <div style={prose}>None of these torrents looks like it’s on {indexer}. Check that {indexer} sent this PM.</div>
                )}
                <PartialWarning group={group} ack={ackPartial} onAck={() => setAckPartial(a => !a)} />
                {skipped.length > 0 && (
                  <div style={prose}>
                    Found {picks.length - skipped.length} of the {picks.length} trumped releases. Not removed:
                    <div style={{ fontFamily: 'var(--mono)', fontSize: 'var(--font-sm)', marginTop: 4, overflowWrap: 'anywhere' }}>
                      {skipped.map((p, i) => <div key={i}>{p.title}</div>)}
                    </div>
                  </div>
                )}
                <GroupTable torrents={torrents} />
                <div style={prose}>
                  Cross-seeds share these files, so they go together. To keep one, remove the others in {clientName} and use <b>Grab only</b>.
                  {outside.length > 0 && ` ${plural(outside.length, 'more torrent')} with this exact name ${outside.length !== 1 ? 'have files of their own and stay' : 'has files of its own and stays'}: ${outside.map(t => t.tracker || t.instance_name || 'no tracker').join(', ')}.`}
                </div>
              </>
            ))}
          </PlanSection>

          {/* What comes */}
          <PlanSection title="Grabbing">
            {!group && busy !== 'search' && (
              <div style={prose}>Searched for once the torrents to remove are settled.</div>
            )}
            {busy === 'search' && <Working>Searching Sonarr/Radarr for the replacement…</Working>}
            {group && heldHere && !search && busy !== 'search' && !conflict && (
              <>
                <div style={prose}>Already in {clientName} on {heldHere.tracker}, so there’s nothing to grab.</div>
                <div style={{ ...MONO_TITLE, lineHeight: 1.45, overflowWrap: 'anywhere' }}>{heldHere.name}</div>
                {!locked && (
                  <div><Button size="sm" variant="ghost" disabled={busy != null} onClick={() => searchAgain()}>Search for it anyway</Button></div>
                )}
              </>
            )}
            {conflict && (
              <WorkflowWarning>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>Two answers for which title this is</div>
                <div>{conflict.message}</div>
                <div style={{ display: 'flex', gap: 8, marginTop: 10, flexWrap: 'wrap' }}>
                  <Button variant="primary" onClick={() => searchAgain(conflict.path_item)} disabled={busy != null}>
                    Search {conflict.path_item?.title}{conflict.path_item?.year ? ` (${conflict.path_item.year})` : ''} — your library files
                  </Button>
                  <Button onClick={() => searchAgain(conflict.title_item)} disabled={busy != null}>
                    Search {conflict.title_item?.title}{conflict.title_item?.year ? ` (${conflict.title_item.year})` : ''} — the new release name
                  </Button>
                </div>
              </WorkflowWarning>
            )}
            {search && (
              <>
                <ArrErrorsWarning errors={search.arr_errors}
                  extra="A release or library item on an instance that did not answer is not shown here." />
                {search.arr_title && (
                  <div style={prose}>
                    Searched <span style={{ color: 'var(--text)' }}>{search.arr_title}{search.arr_year ? ` (${search.arr_year})` : ''}</span>
                    {search.resolved_by === 'path' && ' — matched by the library files this group is hardlinked to'}
                    {search.resolved_by === 'title' && ' — matched by title'}
                  </div>
                )}
                {/* 4b's two-instance flag (Phase 14), said the way Triage's T2 chip
                    says it: which instance the search and the grab go to, and
                    which other instance also holds these files — rather than
                    picking between them silently. */}
                {search.arr_item_ambiguous && search.arr_item_others?.length > 0 && (
                  <span
                    title={`${search.arr_item_others.length + 1} ${search.service === 'radarr' ? 'Radarr' : 'Sonarr'} instances hold the files of this group. The search and the grab go to ${search.connection_name || search.connection_id}. ${search.arr_item_others.map(o => `${o.connection_name || o.connection_id} holds ${o.title || 'it'} too`).join('; ')}.`}
                    style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--yellow)', opacity: 0.9, alignSelf: 'flex-start' }}
                  >
                    on {search.connection_name || search.connection_id} · also {search.arr_item_others.map(o => o.connection_name || o.connection_id).join(', ')}
                  </span>
                )}
                {heldElse.length > 0 && !heldHere && (
                  <div style={prose}>This release is already in {clientName} on {[...new Set(heldElse.map(h => h.tracker || 'an unnamed tracker'))].join(', ')}.</div>
                )}
                {search.failed && (
                  <>
                    <WorkflowError message={search.error} />
                    {!locked && (
                      <div style={{ ...prose, display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                        <Button onClick={() => searchAgain()} disabled={busy != null}>Search again</Button>
                        {search.fallback_url && <span>or grab it manually in <a href={search.fallback_url} target="_blank" rel="noopener noreferrer" style={{ color: ACCENT }}>{serviceName} ↗</a></span>}
                      </div>
                    )}
                  </>
                )}
                {recommended && (
                  <RecommendedRelease cand={recommended} indexer={indexer}
                    selected={choice?.guid === recommended.guid}
                    onSelect={() => !locked && setChoice(recommended)} />
                )}
                {!recommended && !search.failed && (
                  <NoExactMatch search={search} candidates={candidates} indexer={indexer} service={serviceName} />
                )}
                {(recommended || !candidates.length) && !locked && (
                  <div style={{ border: '1px solid var(--border)', borderRadius: 8, overflow: 'hidden' }}>
                    <NoneRow label={dontGrab} selected={declined} onSelect={() => setChoice(null)} />
                  </div>
                )}
                {others.length > 0 && !locked && (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {recommended && (
                      <Disclosure open={showOthers} onClick={() => setShowOthers(s => !s)}>
                        Every other release {serviceName} returned ({others.length})
                      </Disclosure>
                    )}
                    {showOthers && (
                      <CandidateList label="Other releases" rows={others} keyOf={r => r.guid} indexer={indexer}
                        chosenKey={declined ? null : choice?.guid} onChoose={setChoice}
                        othersLabel="other indexers"
                        isTail={r => r.trumped} tailLabel="named like a release being removed"
                        noneLabel={recommended ? null : dontGrab}
                        filterLabel="Filter by name or indexer" />
                    )}
                  </div>
                )}
                {choice && indexer && !choice.pm_tracker && (
                  <WorkflowWarning>
                    The release you picked is on {choice.indexer || 'another indexer'}, not {indexer}, so it doesn’t replace yours on the tracker that sent the PM.
                  </WorkflowWarning>
                )}
              </>
            )}
          </PlanSection>

          {/* What happened */}
          {result && (
            <PlanSection title="Result">
              <div style={{ fontSize: 'var(--font-base)', color: 'var(--text)', lineHeight: 1.7 }}>
                {/* Stage by stage, in the order they ran (S09) — so a swap that
                    stopped half way says which half, and what is left to do. */}
                {(result.stages || []).filter(s => s.status !== 'skipped').map(s => (
                  <div key={s.stage} style={{ display: 'flex', gap: 6, alignItems: 'flex-start',
                                              color: s.status === 'failed' ? 'var(--red)' : 'var(--text)' }}>
                    <span style={{ flexShrink: 0 }}>{s.status === 'failed' ? '✗' : '✓'}</span>
                    <span>{s.message}</span>
                  </div>
                ))}
                {result.grabbed === true && !result.removed && !result.removal_error && torrents.length > 0 && (
                  <div style={{ color: 'var(--text-dim)' }}>The trumped torrents are still in {clientName} — remove them there.</div>
                )}
                {watch && (() => {
                  const pct = watchPercent(watch.status, watch.progress)
                  return (
                    <div style={{ marginTop: 6, display: 'flex', alignItems: 'center', gap: 8, color: watchColor(watch.status) }}>
                      {WATCH_ACTIVE.includes(watch.status) && pct == null && <Spinner size={10} />}
                      <span>Import: {watch.message}{pct != null && ` · ${pct}%`}</span>
                    </div>
                  )
                })()}
                <div style={{ color: 'var(--text-dim)', marginTop: 4 }}>
                  {result.watch_job_id
                    ? 'auditorr follows the download into Sonarr/Radarr — it is in the import panel, bottom right — and re-audits once the import lands.'
                    : result.removed > 0 ? 'The watchdog picks up the change and re-audits.' : null}
                </div>
                <div style={{ marginTop: 14 }}>
                  <Button variant="primary" onClick={trumpAnother}>
                    {result.grabbed === false || result.removal_error
                      || (result.stages || []).some(s => s.status === 'failed')
                      ? '↺ Start over' : 'Trump another →'}
                  </Button>
                </div>
              </div>
            </PlanSection>
          )}
        </div>
      )}

      {settled && !result && torrents.length > 0 && !clientDeleteAllowed && (
        <WorkflowWarning>
          Client deletion is disabled, so the group can’t be removed from here. Enable “Workflow torrent deletion” in <a onClick={() => onNavigate && onNavigate({ tab: 'config' })} style={{ color: 'var(--yellow)', cursor: 'pointer', textDecoration: 'underline' }}>Config → Torrent Source</a>, or grab the replacement only and remove the torrents in {clientName} yourself.
        </WorkflowWarning>
      )}
      {queued && (
        <div ref={queuedRef}>
          <WorkflowWarning>
            <div>{queued.message}</div>
            <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
              <Button onClick={() => handleExecute({ remove: queued.remove, ackOnlyCopy: queued.ackOnlyCopy, force: true })} disabled={busy != null}>Grab anyway</Button>
              <Button onClick={() => { setChoice(null); setQueued(null) }} disabled={busy != null}>Don’t grab</Button>
            </div>
          </WorkflowWarning>
        </div>
      )}

      {/* The one click. It waits, and says for what, rather than offering a
          removal nobody chose a replacement for. */}
      {settled && !result && act.wait !== 'nothing' && (
        <ActionBar summary={
          act.wait === 'release' ? 'Pick the release to grab above, or choose not to grab one.'
            : act.wait === 'partial' ? 'This group may be incomplete. Tick the box above to remove it anyway.'
              : act.grab && act.remove ? `Grabs the replacement first, then removes ${plural(torrents.length, 'torrent')} (${formatBytes(group.total_size)}) with their files. There’s no undo.`
                : act.remove ? `Removes ${plural(torrents.length, 'torrent')} (${formatBytes(group.total_size)}) from ${clientName} with their files. There’s no undo.`
                  : 'Grabs the replacement. Nothing is removed.'
        }>
          {act.grab && (
            <Button variant={act.remove ? 'secondary' : 'primary'} onClick={() => handleExecute({ remove: false })} disabled={busy != null}>
              {act.remove ? 'Grab only' : busy === 'execute' ? 'Grabbing…' : 'Grab replacement'}
            </Button>
          )}
          {act.remove && act.wait !== 'release' && (
            <Button variant="danger" onClick={handleRemove} disabled={busy != null || act.wait != null}>
              {busy === 'execute' ? 'Working…' : `${act.grab ? 'Grab replacement + remove' : 'Remove'} ${plural(torrents.length, 'torrent')}`}
            </Button>
          )}
        </ActionBar>
      )}

      {onlyCopy && (
        <OnlyCopyModal info={onlyCopy} clientName={clientName} busy={busy === 'execute'}
          onCancel={() => setOnlyCopy(null)}
          onConfirm={() => handleExecute({ remove: true, ackOnlyCopy: true, force: onlyCopy.force })} />
      )}
      <SpinKeyframes />
    </WorkflowPage>
  )
}
