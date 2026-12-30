import React, { useState, useEffect, useCallback, useRef } from 'react'
import { createPortal } from 'react-dom'
import { api } from '../../api'
import { formatBytes } from '../../utils'
import { Button, Checkbox, Dot, ITEM_TITLE, Spinner, WorkflowError, WorkflowWarning } from './shared'
import { agoText, isoDay } from './pruneRules'

// ── Prune's delete, and the titles it has set aside (PRUNE P18–P20) ──────────
//
// The server does both halves as operations this polls: the **check** reads the
// arrs, the client, Plex and the disk again and says, title by title, what
// would go and what's refused; the **delete** runs a check's ready titles one
// at a time. Nothing here decides whether a title may go.

const CAPTION = { fontSize: 'var(--font-sm)', color: 'var(--text-dim)', lineHeight: 1.5 }
const READOUT = { fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }
const PROSE = { fontSize: 'var(--font-base)', color: 'var(--text)', lineHeight: 1.6, margin: 0 }
const CARD = { background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', overflow: 'hidden' }

const plural = (n, word, many) => `${n.toLocaleString()} ${n === 1 ? word : (many || `${word}s`)}`
const listText = xs => (xs.length < 2 ? xs.join('') : `${xs.slice(0, -1).join(', ')} and ${xs[xs.length - 1]}`)

// randomUUID is absent on an http:// address that isn't localhost, which is how
// auditorr is usually reached.
const newOperationId = () => (typeof crypto !== 'undefined' && crypto.randomUUID ? crypto.randomUUID()
  : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`)

// One operation, polled while it runs. `lost` is a poll that failed: the server
// carries on whether or not this page can reach it, so it keeps asking.
export function usePruneOp(id) {
  const [op, setOp] = useState(null)
  const [lost, setLost] = useState(null)
  useEffect(() => {
    setOp(null); setLost(null)
    if (!id) return undefined
    let live = true, timer = null
    const ask = () => api.pruneOp(id).then(r => {
      if (!live) return
      setOp(r.op); setLost(null)
      if (r.op.state === 'running') timer = setTimeout(ask, 1000)
    }).catch(e => {
      if (!live) return
      if (e.code === 'not_found') { setOp({ id, state: 'lost', titles: [], message: e.message }); return }
      setLost(e.message)
      timer = setTimeout(ask, 3000)
    })
    ask()
    return () => { live = false; clearTimeout(timer) }
  }, [id])
  return [op, lost]
}

// ── The dialog ───────────────────────────────────────────────────────────────

function Frame({ onClose, children }) {
  useEffect(() => {
    const onKey = e => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])
  // Portal to <body>: the page's fade-in leaves a transform, which makes
  // position:fixed resolve against the page instead of the viewport.
  return createPortal(
    <div onClick={onClose} style={{
      position: 'fixed', inset: 0, zIndex: 200, display: 'flex',
      alignItems: 'center', justifyContent: 'center', background: 'rgba(0,0,0,0.55)',
    }}>
      <div role="dialog" aria-modal="true" aria-label="Delete titles" onClick={e => e.stopPropagation()} style={{
        width: 'min(680px, calc(100vw - 48px))', maxHeight: 'calc(100vh - 96px)',
        display: 'flex', flexDirection: 'column',
        background: 'var(--surface)', border: '1px solid var(--border2)',
        borderRadius: 12, boxShadow: '0 16px 60px rgba(0,0,0,0.5)',
      }}>
        {children}
      </div>
    </div>,
    document.body
  )
}

const Head = ({ title, danger, children }) => (
  <div style={{ padding: '18px 20px 0', display: 'flex', flexDirection: 'column', gap: 10 }}>
    <div style={{ fontSize: 'var(--font-lg)', fontWeight: 700, color: danger ? 'var(--red)' : 'var(--text)' }}>{title}</div>
    {children}
  </div>
)
const Foot = ({ children }) => (
  <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8, padding: '14px 20px 18px' }}>{children}</div>
)
const List = ({ children }) => (
  <div style={{ margin: '14px 20px 0', border: '1px solid var(--border)', borderRadius: 8, overflowY: 'auto', flex: '0 1 auto' }}>{children}</div>
)

function TitleLine({ t, right, rightColor = 'var(--text)' }) {
  return (
    <div style={{ display: 'flex', alignItems: 'baseline', gap: 10 }}>
      <span title={t.title} style={{ ...ITEM_TITLE, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{t.title}</span>
      {t.sub && <span style={{ ...READOUT, flexShrink: 0 }}>{t.sub}</span>}
      <span style={{ flex: 1 }} />
      {right != null && <span style={{ ...READOUT, color: rightColor, flexShrink: 0 }}>{right}</span>}
    </div>
  )
}
const Item = ({ first, children }) => (
  <div data-prune-item style={{ padding: '8px 12px', borderTop: first ? 'none' : '1px solid var(--border)', display: 'flex', flexDirection: 'column', gap: 3 }}>{children}</div>
)

// What an arr's recycling bin does to the space, one sentence for each arr with
// one, or whose setting couldn't be read.
function binNotes(bins, later) {
  return (bins || []).filter(b => b.on !== false).map(b => (b.on == null
    ? `Couldn't read whether ${b.name} has a recycling bin. If it does, its files' space comes back when that's emptied.`
    : `${b.name} moves what it deletes to its recycling bin, so ${later > 0 ? 'that space' : 'the space'} comes back ${b.days > 0 ? `after ${plural(b.days, 'day')}` : 'only when you empty it'}.`))
}

const freesText = (now, later) => (!later ? formatBytes(now)
  : now > 0 ? `${formatBytes(now)} now, ${formatBytes(later)} later` : `${formatBytes(later)} later`)
// The same of a delete under way or over.
const freedText = (now, later, running) => {
  const freed = now > 0 || !later ? `Freed ${formatBytes(now)}${running ? ' so far' : ''}` : ''
  if (!later) return `${freed}.`
  return freed ? `${freed}, and ${formatBytes(later)} comes back later.` : `${formatBytes(later)} comes back later.`
}

const STATUS = {
  waiting:  { word: 'Waiting',        color: 'var(--text-dim)' },
  done:     { word: 'Deleted',        color: 'var(--green)' },
  partial:  { word: 'Partly deleted', color: 'var(--yellow)' },
  refused:  { word: 'Not deleted',    color: 'var(--yellow)' },
  failed:   { word: 'Not deleted',    color: 'var(--red)' },
  stopped:  { word: 'Not deleted',    color: 'var(--text-dim)' },
}
const stageText = client => ({
  recheck: 'Checking it again', unmonitor: 'Unmonitoring', library: 'Deleting library files',
  torrents: `Removing from ${client}`,
})

// `titles` is what's being deleted (`{units, title, sub}`), `opId` a delete
// already running, which the page hands over to show. `onDeleting(id)` tells the
// page one started. `list` is the page's answer the titles were picked from; the
// server turns down one that's too old, so `onStale` has the page read it again,
// and the check goes on with the new one by itself, once. `listError` is that
// read failing. `why` says, by its first unit, what a title that's no candidate
// is protected for (P23): it was picked by hand, and the confirm says so.
export function DeleteDialog({ titles, why, list: from, listError, lastSeeders, client, opId, op, lost, onDeleting, onStale, onClose, onNavigate }) {
  const canDelete = from?.can_delete
  const [planId, setPlanId] = useState(null)
  const [plan, planLost] = usePruneOp(planId)
  const [error, setError] = useState(null)
  const [starting, setStarting] = useState(false)
  const [stale, setStale] = useState(null)      // the list that was too old
  const operation = useRef(null)
  const asked = useRef(false)
  const reread = useRef(false)

  const check = useCallback(() => {
    setError(null); setPlanId(null)
    operation.current = null
    api.prunePlan({ generated_at: from?.generated_at, last_seeders: lastSeeders, titles })
      .then(r => setPlanId(r.op.id))
      .catch(e => {
        if (e.code === 'stale' && !reread.current) { reread.current = true; setStale(from); onStale(); return }
        if (e.code === 'busy' && e.data?.running) { onDeleting(e.data.running); return }
        setError(e.message)
      })
  }, [from, lastSeeders, titles, onStale, onDeleting])
  // Once per opening: the check belongs to the titles the dialog was opened on.
  useEffect(() => {
    if (opId || asked.current) return
    asked.current = true
    check()
  }, [opId, check])
  useEffect(() => {
    if (!stale) return
    if (from !== stale) { setStale(null); check() }
    else if (listError) { setStale(null); setError(listError) }
  }, [stale, from, listError, check])

  const close = () => {
    if (plan?.state === 'running') api.pruneOpStop(plan.id).catch(() => {})
    onClose()
  }

  const confirm = () => {
    setStarting(true); setError(null)
    // Kept until the server answers: if the answer is lost, the same id again
    // gets that delete, never a second one.
    operation.current ||= newOperationId()
    api.pruneExecute({ plan_id: plan.id, operation_id: operation.current })
      .then(r => { setStarting(false); onDeleting(r.op.id) })
      .catch(e => {
        setStarting(false)
        if (e.code === 'stale') operation.current = null
        setError(e.message)
      })
  }

  // ── Deleting, or deleted ──
  if (opId) {
    const list = op?.titles || []
    const running = !op || op.state === 'running'
    const count = s => list.filter(t => t.status === s).length
    const done = count('done'), partial = count('partial')
    const heading = op?.state === 'lost' ? 'Deleting titles'
      : running ? `Deleting ${op ? plural(op.total, 'title') : 'titles'}`
      : done === list.length ? `Deleted ${plural(done, 'title')}`
      : `Deleted ${done} of ${plural(list.length, 'title')}`
    return (
      <Frame onClose={onClose}>
        <Head title={heading}>
          {op && op.state !== 'lost' && (
            <p style={PROSE}>
              {running ? `${op.done} of ${op.total} finished. ` : ''}
              {op.now + op.later > 0 || !running ? freedText(op.now, op.later, running) : ''}
              {!running && op.later > 0 && ` ${binNotes(op.bins, op.later).join(' ')}`}
              {!running && partial > 0 && ` ${plural(partial, 'title was', 'titles were')} only partly deleted, as ${partial === 1 ? 'its row says' : 'their rows say'}.`}
              {!running && done > 0 && ` ${done === 1 ? 'A deleted title stays' : 'Deleted titles stay'} in Sonarr or Radarr, unmonitored. To bring one back, re-grab it under Deleted titles.`}
            </p>
          )}
          {op?.state === 'lost' && <p style={PROSE}>{op.message}</p>}
          {lost && <p style={{ ...CAPTION, margin: 0 }}>Can't reach auditorr ({lost}). It carries on without this page. Asking again.</p>}
        </Head>
        {list.length > 0 && (
          <List>
            {list.map((t, i) => {
              const s = STATUS[t.status] || STATUS.waiting
              return (
                <Item key={t.key} first={i === 0}>
                  <div style={{ display: 'flex', alignItems: 'baseline', gap: 10 }}>
                    <div style={{ flex: 1, minWidth: 0 }}><TitleLine t={t} /></div>
                    {t.status === 'running' ? (
                      <span style={{ ...CAPTION, display: 'inline-flex', alignItems: 'center', gap: 6, color: 'var(--text)', flexShrink: 0 }}>
                        <Spinner />{stageText(client)[t.stage] || 'Working'}
                      </span>
                    ) : (
                      <span style={{ ...CAPTION, display: 'inline-flex', alignItems: 'center', gap: 6, color: s.color, flexShrink: 0 }}>
                        <Dot color={s.color} />{s.word}
                      </span>
                    )}
                    <span style={{ ...READOUT, color: 'var(--text)', minWidth: 76, textAlign: 'right', flexShrink: 0 }}>
                      {t.now + t.later > 0 ? formatBytes(t.now + t.later) : ''}
                    </span>
                  </div>
                  {t.message && <div style={CAPTION}>{t.message}</div>}
                </Item>
              )
            })}
          </List>
        )}
        <Foot>
          <span style={{ flex: 1 }} />
          {running && op && count('waiting') > 0 && (
            <Button onClick={() => api.pruneOpStop(op.id).catch(() => {})} disabled={op.stopping}>
              {op.stopping ? 'Stopping after this title' : 'Stop after this title'}
            </Button>
          )}
          <Button onClick={onClose}>{running ? 'Continue in background' : 'Close'}</Button>
        </Foot>
      </Frame>
    )
  }

  // ── Checking, or ready to confirm ──
  const list = plan?.state === 'done' ? plan.titles : []
  const ready = list.filter(t => t.status === 'ready')
  const left = list.filter(t => t.status !== 'ready')
  const sum = k => ready.reduce((s, t) => s + (t[k] || 0), 0)
  const now = sum('now'), later = sum('later')
  const torrents = sum('torrents')
  const libraryOff = !canDelete?.library
  const torrentsOff = torrents > 0 && !canDelete?.torrents
  const off = [libraryOff && 'deleting library files', torrentsOff && `deleting torrents in ${client}`].filter(Boolean)
  const failed = error || (plan?.state === 'error' ? plan.message : plan?.state === 'lost' ? plan.message : null)
  const arrs = [...new Set(ready.flatMap(t => t.arrs || []))]
  const n = titles.length
  const reasonOf = t => why?.[JSON.stringify(t.units?.[0])]
  const byHand = ready.filter(reasonOf).length

  return (
    <Frame onClose={close}>
      <Head danger title={plan?.state === 'done' ? `Delete ${plural(ready.length, 'title')}` : `Delete ${plural(n, 'title')}`}>
        {failed && <WorkflowError message={failed} />}
        {!failed && plan?.state !== 'done' && (
          <p style={{ ...PROSE, display: 'flex', alignItems: 'center', gap: 10, color: 'var(--text-dim)' }}>
            <Spinner />
            <span>{stale ? 'This list is out of date. Reading it again first.'
              : `Checking ${n === 1 ? 'it' : 'each one'} against Plex, ${client} and your arrs as they are now.`}</span>
            {plan && <span style={READOUT}>{plan.done} of {plan.total}</span>}
          </p>
        )}
        {planLost && <p style={{ ...CAPTION, margin: 0 }}>Can't reach auditorr ({planLost}). Asking again.</p>}
        {plan?.state === 'done' && ready.length > 0 && (
          <>
            <p style={PROSE}>
              {listText(arrs)} {arrs.length === 1 ? 'deletes' : 'delete'} the library files
              {torrents > 0 ? `, then ${client} removes ${torrents === 1 ? 'the torrent' : `the ${torrents} torrents`} with ${torrents === 1 ? 'its' : 'their'} files` : ''}. {ready.length === 1 ? 'The title stays' : 'Each title stays'} in {listText(arrs)},
              unmonitored, so nothing grabs it again. There's no undo, but you can re-grab one from Deleted titles.
            </p>
            {byHand > 0 && (
              <p data-prune-byhand style={PROSE}>
                {byHand === ready.length ? (byHand === 1 ? "It isn't a candidate: its watch class protects it, and it's" : 'None of them are candidates: their watch classes protect them, and they’re')
                  : `${plural(byHand, "isn't a candidate: its watch class protects it, and it's", 'aren’t candidates: their watch classes protect them, and they’re')}`} here because you picked {byHand === 1 ? 'it' : 'them'}.
              </p>
            )}
            {binNotes(plan.bins, later).map(b => <p key={b} style={{ ...CAPTION, margin: 0 }}>{b}</p>)}
            {off.length > 0 && (
              <WorkflowWarning>
                This is what would go. auditorr isn't allowed to delete it yet: {listText(off)} {off.length === 1 ? 'is' : 'are'} off in Settings.
              </WorkflowWarning>
            )}
          </>
        )}
        {plan?.state === 'done' && ready.length === 0 && (
          <p style={PROSE}>{n === 1 ? "It can't be deleted now." : 'None of them can be deleted now.'} Nothing was changed.</p>
        )}
      </Head>

      {list.length > 0 && (
        <List>
          {ready.map((t, i) => (
            <Item key={t.key} first={i === 0}>
              <TitleLine t={t} right={formatBytes(t.now + t.later)} />
              <div style={READOUT}>
                {[plural(t.files, 'library file'), t.torrents ? plural(t.torrents, 'torrent') : 'no torrent', ...(t.trackers || [])].join(' · ')}
              </div>
              {reasonOf(t) && <div data-prune-why style={{ ...CAPTION, color: 'var(--text)' }}>Protected: {reasonOf(t)}</div>}
              {t.extra > 0 && <div style={CAPTION}>{formatBytes(t.extra)} of it is torrent files that aren't in the library.</div>}
              {t.held > 0 && <div style={CAPTION}>{formatBytes(t.held)} stays on disk: another link outside this title holds it.</div>}
            </Item>
          ))}
          {left.length > 0 && ready.length > 0 && (
            <div style={{ ...CAPTION, fontWeight: 600, color: 'var(--text)', borderTop: '1px solid var(--border)', padding: '10px 12px 4px' }}>Left out</div>
          )}
          {left.map((t, i) => (
            <Item key={t.key} first={i === 0}>
              <TitleLine t={t} />
              <div style={CAPTION}>{t.message}</div>
            </Item>
          ))}
        </List>
      )}

      <Foot>
        <span style={{ flex: 1 }} />
        <Button onClick={close} disabled={starting}>{plan?.state === 'done' && ready.length === 0 ? 'Close' : 'Cancel'}</Button>
        {failed && (
          <Button disabled={starting} onClick={plan?.state === 'done' && operation.current ? confirm : check}>Try again</Button>
        )}
        {plan?.state === 'done' && ready.length > 0 && off.length > 0 && (
          <Button onClick={() => { onClose(); onNavigate({ tab: 'config', ...(libraryOff ? { section: 'media_server' } : {}) }) }}>Open Settings</Button>
        )}
        {!failed && plan?.state === 'done' && ready.length > 0 && off.length === 0 && (
          <Button variant="danger" onClick={confirm} disabled={starting}>
            {starting ? 'Starting…' : `Delete ${plural(ready.length, 'title')} · frees ${freesText(now, later)}`}
          </Button>
        )}
      </Foot>
    </Frame>
  )
}

// ── Ignored and deleted titles ───────────────────────────────────────────────

function SetAsideRow({ checked, onToggle, t, word, right, message, last }) {
  return (
    <div data-prune-aside onClick={onToggle} style={{ padding: '8px 14px', borderBottom: last ? 'none' : '1px solid var(--border)', cursor: 'pointer', display: 'flex', flexDirection: 'column', gap: 3 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0 }}>
        <Checkbox checked={checked} onChange={onToggle} />
        <span title={t.title} style={{ ...ITEM_TITLE, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{t.title || 'Untitled'}</span>
        {t.sub && <span style={t.sub === 'Whole show' ? CAPTION : READOUT}>{t.sub}</span>}
        <span style={{ flex: 1 }} />
        {word}
        <span style={{ ...READOUT, color: 'var(--text)', minWidth: 84, textAlign: 'right', flexShrink: 0 }}>{right}</span>
      </div>
      {message && <div style={{ ...CAPTION, paddingLeft: 25 }}>{message}</div>}
    </div>
  )
}

const when = (at, today) => {
  const day = isoDay(String(at || '').slice(0, 10))
  return day == null ? '' : day >= today ? 'today' : `${agoText(today, day)} ago`
}

export function IgnoredList({ rows, selected, onToggle, today }) {
  return (
    <div style={CARD}>
      {rows.map((e, i) => (
        <SetAsideRow key={e.id} t={e} checked={selected.has(`i:${e.id}`)} onToggle={() => onToggle([`i:${e.id}`])}
          word={<span style={READOUT}>{when(e.at, today)}</span>}
          right={e.titles > 0 ? formatBytes(e.freed) : ''}
          message={e.titles === 0 ? 'Not in the library now, or too new for the last scan.' : null}
          last={i === rows.length - 1} />
      ))}
    </div>
  )
}

const RECORD = {
  running:     { word: 'Deleting now',   color: 'var(--text)' },
  done:        { word: 'Deleted',        color: 'var(--text-dim)' },
  partial:     { word: 'Partly deleted', color: 'var(--yellow)' },
  interrupted: { word: 'Interrupted',    color: 'var(--yellow)' },
}

export function PrunedList({ rows, selected, onToggle, today, client }) {
  return (
    <div style={CARD}>
      {rows.map((r, i) => {
        const s = RECORD[r.status] || RECORD.done
        const message = [
          r.message || (r.status === 'interrupted'
            ? `auditorr stopped while deleting it. Check it in Sonarr or Radarr and in ${client}: it may be unmonitored, and some of its files may be gone.` : null),
          r.regrabbed_at ? `Re-grab requested ${when(r.regrabbed_at, today)}.` : null,
        ].filter(Boolean).join(' ')
        return (
          <SetAsideRow key={r.id} t={r} checked={selected.has(`d:${r.id}`)} onToggle={() => onToggle([`d:${r.id}`])}
            word={(
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 10, flexShrink: 0 }}>
                {r.status !== 'done' && (
                  <span style={{ ...CAPTION, display: 'inline-flex', alignItems: 'center', gap: 6, color: s.color }}><Dot color={s.color} />{s.word}</span>
                )}
                <span style={READOUT}>{when(r.at, today)}</span>
              </span>
            )}
            right={formatBytes((r.now || 0) + (r.later || 0))} message={message} last={i === rows.length - 1} />
        )
      })}
    </div>
  )
}
