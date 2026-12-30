import React, { useState, useEffect, useMemo, useCallback, useRef } from 'react'
import { createPortal } from 'react-dom'
import { api } from '../../api'
import { formatBytes } from '../../utils'
import { useToast } from '../Toast'
import {
  WorkflowPage, WorkflowHeader, EmptyState, LoadingRow, WorkflowError, WorkflowWarning, WorkflowCrossLink,
  ArrErrorsWarning, ActionBar, Button, Spinner, SpinKeyframes, SectionHeading, QualityChip, Checkbox,
  ITEM_TITLE, MONO_TITLE, Dot, tint, useAuditComplete, ConfirmExcludeModal, regKey, RegistrationWarning, Segmented, Disclosure,
} from './shared'
import { ReplaceModal, SeasonPackModal, ForceImportModal } from './SeasonPack'
import { ListFilterBar, useListFilters, usePruneSelection, DURATION_UNITS, SIZE_UNITS } from './ListFilters'
import { emptyFilterState } from './listFilterRules'

const VERDICTS = [
  {
    key: 'dead_seed', label: 'Dead Seeds — imported', color: 'var(--green)',
    desc: 'Tracker-dead (trumped, deleted, or nuked) but already imported: your library holds a hardlink to the same data, so deleting these via the client is completely lossless. The safest cleanup there is.',
  },
  {
    key: 'dead_registration', label: 'Dead Registration — payload alive', color: 'var(--green)',
    desc: 'The tracker dropped this torrent, but its data is still alive — seeding on a working cross-seed and/or hardlinked in your library, and each row says which. Remove just the dead registration: auditorr deletes its files only when nothing that stays in your client uses them, and keeps them whenever it cannot check — so a live seed is never broken.',
  },
  {
    key: 'unregistered', label: 'Unregistered — not imported', color: 'var(--red)',
    desc: 'Tracker-dead and NOT in your library — this torrent holds the only copy of the data. Seeding earns nothing, but deleting loses the files, so decide whether anything here is worth keeping first.',
  },
  {
    key: 'superseded', label: 'Superseded', color: 'var(--yellow)',
    desc: 'Your library already has this title, usually at a different quality. Keep seeding for ratio, or delete if the torrent is dead weight.',
  },
  {
    key: 'import_pending', label: 'Import Pending', color: 'var(--blue)',
    desc: 'Managed by Sonarr/Radarr but missing from the library — the import likely failed or was skipped. Retry import asks them to try again.',
  },
  {
    key: 'library_unknown', label: 'Could Not Check', color: 'var(--yellow)',
    desc: 'A Sonarr/Radarr instance did not answer, so auditorr could not establish whether your library holds these. They are NOT “not in library” — that verdict means no arr has ever heard of a title, and no arr answered. Fix the connection above and reload before acting on anything here.',
  },
  {
    key: 'not_in_library', label: 'Not in Library', color: 'var(--text-dim)',
    desc: 'No matching title in any Sonarr/Radarr instance, alternate titles included. Nothing in your library holds this, so these files are the only copy — deleting loses them. Manual downloads belong in your exclusions.',
  },
]

const VERDICT_LABEL = Object.fromEntries(VERDICTS.map(v => [v.key, v.label]))

// What the list can be narrowed by. Trackers and size come with the audit; seed
// time, age and ratio only with live verification (`applyDetails`), so until a
// row is verified it has none of them, and an active range on one hides it —
// counted, and named in the bar, rather than shown as if it matched.
const FILTER_FIELDS = [
  { key: 'q', kind: 'search', placeholder: 'Search title or path…',
    text: i => `${i.parsed?.title || ''} ${i.rep_path || ''}` },
  { key: 'trackers', kind: 'trackers', get: i => i.trackers },
  { key: 'seed', kind: 'range', label: 'Seed time', defaultUnit: 'd',
    units: { h: DURATION_UNITS.h, d: DURATION_UNITS.d, mo: DURATION_UNITS.mo },
    hint: 'How long the torrent has seeded, from the client (live)',
    get: i => i.seeding_time },
  { key: 'added', kind: 'range', label: 'Added', suffix: 'ago', defaultUnit: 'd',
    units: { d: DURATION_UNITS.d, mo: DURATION_UNITS.mo, y: DURATION_UNITS.y },
    hint: 'How long ago the client added the torrent (live)',
    get: (i, now) => (i.added_on ? now - i.added_on : null) },
  { key: 'ratio', kind: 'range', label: 'Ratio', hint: 'Upload ratio, from the client (live)',
    get: i => i.ratio },
  { key: 'size', kind: 'range', label: 'Size', defaultUnit: 'GB', units: SIZE_UNITS,
    hint: 'The whole torrent where the client reported it, else the files this row lists',
    get: i => i.torrent_size ?? i.total_size },
]

// Superseded sub-buckets — what to do depends on how the orphaned torrent's
// quality compares to the library file it duplicates. The 'duplicate' bucket
// is special: it's a byte-identical copy (not just same quality), so it goes
// first and points at Dedupe instead of being a keep/delete judgement call.
const QUALITY_BUCKETS = [
  {
    key: 'duplicate', label: 'Duplicate of an existing copy', color: 'var(--purple)',
    desc: 'A byte-identical copy already exists on disk but isn’t hardlinked — wasted space. Hardlink it in the Dedupe workflow to reclaim the space losslessly, no need to stop seeding.',
  },
  {
    key: 'higher', label: 'Higher quality than library', color: 'var(--green)',
    desc: 'Better than what your library holds. Retry import lets Sonarr/Radarr upgrade the library copy, unless you chose the lower quality on purpose (a smaller profile, or a pack you replaced the season with). Then this torrent is yours to keep seeding or remove.',
  },
  {
    key: 'same', label: 'Same quality as library', color: 'var(--blue)',
    desc: 'A separate release at the same quality (not a byte-identical copy) — pure ratio padding. Keep seeding or delete, nothing to upgrade. For a pack, at least one episode matches and none is better, and Force import swaps in only the matching ones.',
  },
  {
    key: 'lower', label: 'Lower quality than library', color: 'var(--yellow)',
    desc: 'Your library already has better. Safe to delete once the torrent has earned its keep. Or seed this one instead: select it and Force import over … puts it over the library file, saying first whether the better file stays on disk.',
  },
  {
    key: 'unknown', label: 'Quality comparison unavailable', color: 'var(--text-dim)',
    desc: 'One side of the comparison could not be parsed — check the quality chips on each row before acting.',
  },
]

// A row is a torrent **registration** (S05): the same hash on two qui instances
// is two rows, verified and removed independently. Path-keyed rows have no hash.
function itemKey(item) {
  return item.hash ? regKey(item) : item.rep_path
}

// Live-verify batch size. Batches go out sequentially and stay under the
// server's per-request cap, so the tracker fan-out never runs wider than the
// 8-worker ceiling qui/qBittorrent are known to tolerate.
const VERIFY_CHUNK = 150

// Resolve an item's verdict for a live tracker health answer using the
// alternatives precomputed by phase 1 (null → recovered; the row drops).
function verdictUnder(item, health) {
  const alts = item.verdict_alternatives
  if (!alts) return item.verdict
  if (health === 'working') return alts.working
  if (health === 'unregistered') return alts.unregistered
  return alts.other
}

// Which superseded sub-bucket an item belongs to. A byte-identical duplicate
// always wins over its quality comparison — it's a Dedupe target, not a
// keep/delete call — so it never also shows up under same/higher/lower.
function qualityBucket(item) {
  if (item.is_duplicate) return 'duplicate'
  return item.library?.quality_cmp || 'unknown'
}

// The library file qualities a row is compared with. T21 — a pack's episodes can
// sit against library files of different qualities, and each one is named.
function libQualitiesOf(lib) {
  return lib ? (lib.qualities || (lib.quality_name ? [lib.quality_name] : [])) : []
}

// Default delete scope: a superseded torrent whose library copy is the better
// one is dead weight → remove the whole cross-seed group. Everything else
// defaults to the single recorded torrent — and so does a row that is itself
// unsure what it is: a title two instances hold (T2 — a wrong-instance `lower`
// is exactly what used to pre-select a whole group) or a torrent whose files
// earned different verdicts (T5).
function defaultScope(item) {
  if (item.verdict !== 'superseded' || item.library?.quality_cmp !== 'lower') return 'one'
  if ((item.library.others || []).length > 0 || item.verdict_spread) return 'one'
  return 'all'
}

// When the client added the torrent, as an age — how long a row has been a
// problem is the cheapest context there is (T9). Live-only: verify fills it in.
function addedAgeLabel(addedOn) {
  if (!addedOn) return null
  const days = Math.floor((Date.now() / 1000 - addedOn) / 86400)
  if (days < 1) return 'added today'
  if (days < 30) return `added ${days}d ago`
  if (days < 365) return `added ${Math.floor(days / 30)}mo ago`
  return `added ${Math.floor(days / 365)}y ago`
}

// Why a removal keeps or deletes a torrent's files, in the server's terms.
const FILE_REASON = {
  requested:        'nothing that stays in the client uses these files',
  shared:           'a torrent that stays shares these files',
  unknown:          'auditorr could not check what else uses them',
  unusable_listing: 'auditorr could not read this torrent’s file list',
  not_in_client:    'it is no longer in the client',
}

// The file decision the server will make for one torrent of this removal —
// `_removal_file_decision` in app.py, applied to the removal set the modal is
// about to post, from what `resolve_groups` returned. The server resolves again
// at confirm and refuses (409 plan_changed) anything shown here keeping its
// files that it would now delete, so a disagreement between the two can only
// ever fail safe.
function fileDecision(member, removal, checked) {
  const own = member?.reason?.all
  if (own === 'unusable_listing' || own === 'not_in_client') return { files: 'keep', reason: own }
  if ((member?.shares_with || []).some(h => !removal.has(h))) return { files: 'keep', reason: 'shared' }
  if (!checked) return { files: 'keep', reason: 'unknown' }
  return { files: 'delete', reason: 'requested' }
}

// "10 of 18 files · 40 GB of 72 GB" — a row can list a subset of its torrent (a
// partly imported torrent, an excluded file) while a delete removes all of it
// (T5). The file total comes from the audit; the size arrives with verify.
function subsetLabel(item) {
  const filesDiffer = item.torrent_files > item.file_count
  const sizeDiffers = item.torrent_size > item.total_size
  if (!filesDiffer && !sizeDiffers) return item.file_count > 1 ? `${item.file_count} files` : null
  const files = filesDiffer
    ? `${item.file_count} of ${item.torrent_files} files`
    : `${item.file_count} file${item.file_count !== 1 ? 's' : ''}`
  return sizeDiffers ? `${files} · ${formatBytes(item.total_size)} of ${formatBytes(item.torrent_size)}` : files
}

// Compact duration for seeding time — the hit-and-run tiebreaker, so days
// are the unit that matters
function formatDuration(secs) {
  if (secs == null) return null
  const d = secs / 86400
  if (d >= 1) return `${d >= 10 ? Math.round(d) : d.toFixed(1)}d`
  const h = secs / 3600
  if (h >= 1) return `${Math.round(h)}h`
  return `${Math.max(1, Math.round(secs / 60))}m`
}

// A torrent's name for a person to read: the parsed title ("The Show"), else
// the release folder / file name when parsing found nothing.
function torrentSearchName(item) {
  if (item.parsed?.title) return item.parsed.title
  const paths = (item.paths || []).map(p => p.replace(/\\/g, '/'))
  if (paths.length === 0) return ''
  const fileBase = () => (paths[0].split('/').pop() || '').replace(/\.[^.]+$/, '')
  if (paths.length === 1) return fileBase()
  const segLists = paths.map(p => p.split('/').slice(0, -1))
  if (segLists.some(s => s.length === 0)) return fileBase()
  let common = segLists[0]
  for (const segs of segLists.slice(1)) {
    let i = 0
    while (i < common.length && i < segs.length && common[i] === segs[i]) i++
    common = common.slice(0, i)
  }
  return common.length > 0 ? common[common.length - 1] : fileBase()
}

// The bulk Force import replaces the file the arr already holds, so it is only
// offered where auditorr scored this release as the *same* quality as that
// file. A downgrade is never forced in bulk: it goes one row at a time through
// `canForceOver`'s dialog, which reads both files live first.
function canForceImport(item) {
  const lib = item.library
  return !!lib && lib.quality_cmp === 'same' && !!lib.arr_id && !!lib.connection_id
}

// Retry import asks the arr to import under its own rules, which take a new
// file or an upgrade and nothing else. So it's offered only where that can
// succeed: not on a torrent that's already imported (a dead seed or
// registration), not on a title no arr knows, and not over a library file at
// least as good as this release. It used to be offered on every row, and on a
// lower one it could only fail Radarr's "not an upgrade" check.
function canRetryImport(item) {
  if (['dead_seed', 'dead_registration', 'not_in_library'].includes(item.verdict)) return false
  const lib = item.library
  return !(lib?.quality_name && (item.is_duplicate || lib.quality_cmp === 'same' || lib.quality_cmp === 'lower'))
}

// T26 — one release forced over the library file it's lower than (or can't be
// compared with), for a Radarr movie or a single Sonarr episode. The arrs
// refuse these themselves, because they aren't upgrades. The dialog reads both
// files live and says whether the better one stays on disk (another hardlink)
// or is deleted (T24's unseeded case, behind its switch). A Sonarr pack
// switches its season over instead (`canReplace`).
function canForceOver(item) {
  const lib = item.library
  if (item.verdict !== 'superseded' || !item.hash || item.is_duplicate) return false
  if (lib?.quality_cmp !== 'lower' && lib?.quality_cmp !== 'unknown') return false
  if (lib.service === 'radarr') return lib.arr_id != null && !!lib.connection_id
  return canReplace(item) && !isPack(item)
}

// What the force-import dialog posts: a movie, with the videos the audit
// matched to it (a collection's other films are never imported over it), or
// the episode's season.
function forceParams(item) {
  const lib = item.library
  return lib.service === 'radarr'
    ? { service: 'radarr', hash: item.hash, instance_id: item.instance_id,
        connection_id: lib.connection_id, arr_id: lib.arr_id, files: lib.match_files || [] }
    : replaceParams(item)
}

// The arr reports every scan command as completed even when its import
// decision refused every file, so the reasons are the only real signal.
function rejectionSummary(rejected) {
  const reasons = [...new Set(rejected.flatMap(r => r.rejections || []))]
  if (reasons.length === 0) return 'no reason given'
  return reasons.slice(0, 2).join(' · ') + (reasons.length > 2 ? ` (+${reasons.length - 2} more)` : '')
}

// Exclusion rules come from the server (`item.exclusion_patterns`), not from
// here. Deriving them client-side was wrong twice (T6): the rules were built
// from raw paths, so a release name containing `[`, `*` or `?` became a glob
// that matched nothing — or matched more than was selected (C8) — and the
// common folder was derived from `item.paths`, which for a **partially
// imported** torrent holds only the not-imported files while their common
// folder is the release folder that also holds the imported ones. Only the
// audit can see that, so only the server can answer it.
//
// `dead_registration` rows carry an empty list and render no Exclude action at
// all: those paths belong to the *healthy carrier* — a file a working
// cross-seed is seeding right now — so excluding one hides a live file while
// the dead registration it was meant to address stays in the client. Absent
// rather than disabled, because the row already carries its reason.
const canExclude = item => (item.exclusion_patterns || []).length > 0

// " · S01E01–E02" — the season and every episode the row's videos hold
// (`item.episodes`, the server's). It used to be the representative file's
// episode alone, so a season pack read as one episode beside "2 of 6 files". A
// multi-file row with no episode list (an extra with no number, a pack spanning
// seasons) names none rather than one file's.
function episodeTag(item) {
  const p = item.parsed || {}
  if (p.season == null) return ''
  const pad = n => String(n).padStart(2, '0')
  const season = `S${pad(p.season)}`
  const eps = item.episodes || []
  if (eps.length > 1) {
    const runs = []
    for (const e of eps) {
      const last = runs[runs.length - 1]
      if (last && e === last[1] + 1) last[1] = e
      else runs.push([e, e])
    }
    if (runs.length > 3) return ` · ${season} · ${eps.length} episodes`
    return ` · ${season}${runs.map(([a, b]) => a === b ? `E${pad(a)}` : `E${pad(a)}–E${pad(b)}`).join(', ')}`
  }
  if (eps.length === 0 && item.file_count > 1) return ''
  return ` · ${season}${p.episode != null ? 'E' + pad(p.episode) : ' pack'}`
}

// T22 — a superseded Sonarr row whose torrent can replace its season's library
// files. The verdict is the live one: a pack verify finds unregistered is no
// pack to consolidate on.
function canReplace(item) {
  return !!item.season_key && item.verdict === 'superseded' && !!item.hash
}

function isPack(item) {
  return item.file_count > 1 || (item.episodes || []).length > 1 || item.torrent_files > 1
}

// "SbR · 1080p Bluray" — how the replace dialog and its chip name a pack.
function packName(item) {
  const q = item.parsed?.quality_label
  return [item.release_group, q].filter(Boolean).join(' · ') || torrentSearchName(item)
}

// T25 — a dead seed of a Sonarr season: the tracker killed it, and at the end of
// a season that usually means it posted a pack. Where to look for it.
function seasonPackTarget(item) {
  const lib = item.library
  const season = item.parsed?.season
  if (item.verdict !== 'dead_seed' || lib?.service !== 'sonarr' || lib.arr_id == null
      || !lib.connection_id || season == null) return null
  return { connection_id: lib.connection_id, arr_id: lib.arr_id, season,
           title: lib.title || item.parsed?.title, trackers: item.trackers || [] }
}

// The server's `season_key`, for any row of a Sonarr season.
function seasonKeyOf(item) {
  const lib = item.library
  const season = item.parsed?.season
  if (lib?.service !== 'sonarr' || lib.arr_id == null || !lib.connection_id || season == null) return null
  return `${lib.connection_id}|${lib.arr_id}|${season}`
}

// Seasons switched over this session, so a replaced season's line doesn't come
// back as a Find line built from its dead singles. Cleared with DISMISSED.
const SWITCHED = new Set()

// Switching a finished season over to its pack, as one list with the season as
// the unit: a pack in the client that can replace the library (T22), else a
// season whose singles the tracker dropped (T25). A lone dead single is left to
// its row's chip: one dead episode is a trump or a nuke more often than a
// season's end. A season whose singles died leads, since that's the season
// being over; then seasons with a pack; then the ones still to find a pack for.
function seasonSwitches(items) {
  const seasons = new Map()
  for (const i of items) {
    const key = seasonKeyOf(i)
    if (!key || SWITCHED.has(key)) continue
    const s = seasons.get(key) || { key, packs: [], dead: [] }
    if (canReplace(i) && isPack(i)) s.packs.push(i)
    else if (seasonPackTarget(i)) s.dead.push(i)
    seasons.set(key, s)
  }
  const size = i => i.torrent_size ?? i.total_size ?? 0
  const out = []
  for (const s of seasons.values()) {
    if (s.packs.length) {
      const lead = s.packs.find(p => p.reg === p.season_pick) || [...s.packs].sort((a, b) => size(b) - size(a))[0]
      out.push({ ...s, kind: 'replace', lead })
    } else if (s.dead.length >= 2) {
      const lead = s.dead[0]
      const target = { ...seasonPackTarget(lead), trackers: [...new Set(s.dead.flatMap(d => d.trackers || []))], key: s.key }
      out.push({ ...s, kind: 'find', lead, target })
    }
  }
  const order = s => (s.kind === 'replace' ? 0 : 2) + (s.dead.length ? 0 : 1)
  const name = s => `${s.lead.library?.title || s.lead.parsed?.title || ''} ${String(s.lead.parsed?.season).padStart(3, '0')}`
  return out.sort((a, b) => order(a) - order(b) || b.dead.length - a.dead.length || name(a).localeCompare(name(b)))
}

const SWITCHES_SHOWN = 4

// The season-pack step, at the top of the page because it's the normal end of
// a season rather than an exception: the singles' tracker posts a pack, and the
// library moves onto it. The first season's button is the page's one primary.
function SeasonSwitches({ seasons, clientName, onReplace, onFind }) {
  const [open, setOpen] = useState(false)
  if (seasons.length === 0) return null
  const shown = open ? seasons : seasons.slice(0, SWITCHES_SHOWN)
  const ready = seasons.filter(s => s.kind === 'replace').length
  const meta = [ready && `${ready} ready`, seasons.length - ready && `${seasons.length - ready} to find`]
    .filter(Boolean).join(' · ')
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <SectionHeading check={null} dot="var(--green)" title="Switch seasons over to a pack" meta={meta}
        desc={`When a season ends, a good tracker drops its single episodes and posts a pack. Move your library onto the pack, as hardlinks, and one torrent seeds the whole season. You see every episode before anything changes, and nothing leaves ${clientName}.`}
      />
      <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', overflow: 'hidden' }}>
        {shown.map((s, n) => (
          <SeasonSwitchRow key={s.key} season={s} lead={n === 0} clientName={clientName}
            onReplace={onReplace} onFind={onFind} />
        ))}
      </div>
      {seasons.length > SWITCHES_SHOWN && (
        <div style={{ marginLeft: 42 }}>
          <Disclosure open={open} onClick={() => setOpen(o => !o)}>
            {open ? 'Show fewer' : `${seasons.length - SWITCHES_SHOWN} more season${seasons.length - SWITCHES_SHOWN !== 1 ? 's' : ''}`}
          </Disclosure>
        </div>
      )}
    </div>
  )
}

function SeasonSwitchRow({ season: s, lead, clientName, onReplace, onFind }) {
  const item = s.lead
  const lib = item.library || {}
  const sNum = `S${String(item.parsed?.season).padStart(2, '0')}`
  const libQualities = libQualitiesOf(lib)
  const dead = s.dead.length
  const others = s.packs.length - 1
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 14, padding: '12px 14px', borderBottom: '1px solid var(--border)' }}>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ ...ITEM_TITLE, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {lib.title || item.parsed?.title}{lib.year ? ` (${lib.year})` : ''} · {sNum}
        </div>
        {s.kind === 'replace' && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 5, flexWrap: 'wrap' }}>
            <span title={item.name || item.rep_path} style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text)' }}>
              {packName(item)}
            </span>
            <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }}>
              {formatBytes(item.torrent_size ?? item.total_size)} · in {clientName}
              {others > 0 ? ` · ${others} other pack${others !== 1 ? 's' : ''}` : ''}
              {libQualities.length > 0 ? ' ·' : ''}
            </span>
            {libQualities.length > 0 && (
              <>
                <span style={{ fontSize: 'var(--font-sm)', color: 'var(--text-dim)' }}>vs library</span>
                {libQualities.map(q => <QualityChip key={q} label={q} dim unknown />)}
              </>
            )}
          </div>
        )}
        {dead > 0 && (
          <div style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', marginTop: 4 }}>
            {s.kind === 'replace'
              ? `The tracker dropped ${dead === 1 ? 'one' : dead} of this season’s singles.`
              : `The tracker dropped ${dead} of this season’s singles, which usually means it posted a pack. auditorr looks in ${clientName} first, then searches Sonarr.`}
          </div>
        )}
      </div>
      {s.kind === 'replace' ? (
        <Button variant={lead ? 'primary' : 'secondary'} onClick={() => onReplace(item)}
          title="Import the pack over the files Sonarr holds for this season, as hardlinks. The dialog shows each episode before anything happens."
        >
          Replace {sNum} with this pack…
        </Button>
      ) : (
        <Button variant={lead ? 'primary' : 'secondary'} onClick={() => onFind(s.target)}
          title="Look for this season's pack in your client, else search Sonarr's indexers for one, then replace the season with it"
        >
          Find season pack…
        </Button>
      )}
    </div>
  )
}

// T28 — Sonarr's and Radarr's stuck downloads, read live (`/triage/queue`) and
// classified by what auditorr can prove about each one's torrent. Each verdict
// is a word beside its dot, never a colour alone.
const QUEUE_VERDICTS = {
  in_library:     { label: 'Already in your library', color: 'var(--green)' },
  not_in_client:  { label: 'Not in your client',      color: 'var(--green)' },
  not_in_library: { label: 'Not imported',            color: 'var(--red)' },
  downloading:    { label: 'Still downloading',       color: 'var(--text-dim)' },
  unknown:        { label: 'Couldn’t check',          color: 'var(--yellow)' },
}

// The arr's tracked state, as words.
const QUEUE_STATES = {
  importblocked: 'import blocked', importpending: 'import pending', importing: 'importing',
  downloading: 'downloading', failedpending: 'failed', failed: 'failed',
}

const plural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`

// The Triage row a queue item's torrent is, by registration.
function triageRowFor(qItem, items) {
  const t = qItem.torrent
  if (!t) return null
  return items.find(i => i.hash && regKey(i) === t.reg) || null
}

// T28 amendment 1 — how a `not_in_library` download compares with what the arr
// holds, read off its Triage row: the row's own quality bucket (T21's fold over
// every episode), so this line and the row below can't disagree. A download
// the arr already holds a file at least as good as isn't an import problem, and
// read "Not imported" in red it looked like one. Only where the row matched the
// arr item the queue names (the row's match is auditorr's, by title; the
// queue's is the arr's own), and only on a positive answer: anything else is
// null, and the line says what it said before.
//   lower · same · duplicate   the arr is right not to import it
//   higher                     the arr should have taken it as an upgrade
//   no_file                    the arr holds the title but no file for it
function queueComparison(q, row) {
  const lib = row?.library
  if (q.verdict !== 'not_in_library' || !lib) return null
  if (lib.service !== q.service || lib.connection_id !== q.connection_id || lib.arr_id !== q.arr_id) return null
  if (row.verdict === 'import_pending') return 'no_file'
  if (row.verdict !== 'superseded') return null
  const bucket = qualityBucket(row)
  return bucket === 'unknown' ? null : bucket
}

const NOT_AN_UPGRADE = new Set(['lower', 'same', 'duplicate'])

// A line's label and dot: for a download that isn't an upgrade, its row's
// sub-heading below, in that sub-heading's colour.
function queueLabel(q, cmp) {
  const bucket = NOT_AN_UPGRADE.has(cmp) && QUALITY_BUCKETS.find(b => b.key === cmp)
  return bucket ? { label: bucket.label, color: bucket.color } : (QUEUE_VERDICTS[q.verdict] || QUEUE_VERDICTS.unknown)
}

// The order lines are read in: what auditorr proved is settled, then the real
// import problems, then downloads the arr is right to refuse, then the rest.
const QUEUE_ORDER = ['in_library', 'not_in_client', 'not_in_library', 'not_an_upgrade', 'downloading', 'unknown']

// What auditorr found, as one sentence. `arrName` is the instance's own name.
function queueFinding(q, clientName, row, cmp) {
  const arrName = q.connection_name || (q.service === 'radarr' ? 'Radarr' : 'Sonarr')
  const title = q.service === 'radarr' ? 'movie' : 'series'
  switch (q.verdict) {
    case 'in_library':
      return `Every video in it (${q.videos}) is a file ${arrName} already holds, hardlinked from the torrent in ${clientName}. Nothing is left to import.`
    case 'not_in_client':
      return `No torrent in ${clientName} has this download’s hash, so there’s nothing left for ${arrName} to import from it.`
    case 'not_in_library': {
      const lead = q.videos === 0
        ? 'It holds no video file.'
        : `${q.linked} of ${plural(q.videos, 'video')} ${q.linked === 1 || q.videos === 1 ? 'is' : 'are'} in your library.`
      if (cmp) {
        // "0 of 1 video is in your library" is what read as a failure; it's said
        // only where part of the download is the library's.
        const found = comparedFinding(q, row, cmp, arrName)
        return q.linked > 0 ? `${lead} ${found}` : found
      }
      return row
        ? `${lead} The torrent is a Triage row below, where Retry import and Force import are.`
        : `${lead} The last scan didn’t list it in Triage; the next one will, unless its files are excluded.`
    }
    case 'downloading':
      return `${clientName} hasn’t finished this torrent, so ${arrName}’s warning is about the download, not the import.`
    default:
      switch (q.reason) {
        case 'usenet': return 'A Usenet download has no torrent for auditorr to check.'
        case 'no_download_id': return `${arrName} gave no torrent hash for this download.`
        case 'client_unavailable': return `${clientName} didn’t answer in full, so auditorr couldn’t look for this torrent.`
        case 'other_client': return `It isn’t in ${clientName}, and nothing else in ${arrName}’s queue from “${q.download_client || 'its download client'}” is either, so that may be a client auditorr doesn’t read.`
        case 'ambiguous': return `This torrent is registered on more than one instance (${(q.instances || []).join(', ')}), and auditorr won’t pick one.`
        case 'listing_unavailable': return `${clientName} didn’t return this torrent’s file list.`
        case 'stat_failed': return 'auditorr couldn’t read one of its files on disk.'
        case 'arr_unavailable': return `${arrName} didn’t list this ${title}’s library files.`
        case 'no_arr_item': return `${arrName} couldn’t tell which ${title} this download is, and its videos have hardlinks auditorr can’t place.`
        case 'completion_unknown': return `${clientName} didn’t say whether this torrent is finished.`
        case 'not_checked': return 'auditorr checks the first 50 stuck downloads each time the page opens.'
        default: return 'auditorr couldn’t check this download.'
      }
  }
}

// The sentence for a download its Triage row compared with the library file.
function comparedFinding(q, row, cmp, arrName) {
  const holds = libQualitiesOf(row.library).join(' and ') || 'a file'
  const what = q.service === 'radarr' ? 'this movie' : q.episodes > 1 ? 'these episodes' : 'this episode'
  const mine = row.parsed?.quality_label ? ` (${row.parsed.quality_label})` : ''
  switch (cmp) {
    case 'lower':
      return `${arrName} already holds ${holds} for ${what}, better than this download${mine}, so it isn’t an upgrade and nothing is missing from your library.`
    case 'same':
      return `${arrName} already holds ${holds} for ${what}, the same quality as this download${mine}, so it isn’t an upgrade and nothing is missing from your library.`
    case 'duplicate':
      return `${arrName} already holds ${holds} for ${what}, and a byte-identical copy of this download is already on disk without a hardlink between them. Nothing is missing from your library; Dedupe can link the two.`
    case 'higher':
      return `It’s better than the ${holds} ${arrName} holds for ${what}, so ${arrName} should have taken it as an upgrade. Retry import on its Triage row below asks again.`
    default:   // no_file
      return `${arrName} holds no file for ${what}, so this is an import that failed. Retry import on its Triage row below asks again.`
  }
}

function queueSectionTitle(items) {
  const services = new Set(items.map(i => i.service))
  if (services.size > 1) return 'Stuck in Sonarr’s and Radarr’s queues'
  return services.has('radarr') ? 'Stuck in Radarr’s queue' : 'Stuck in Sonarr’s queue'
}

// The section's warnings: a queue read that failed, an arr that didn't answer,
// a config the arrs couldn't be read from. Each is said, never an empty queue.
function QueueProblems({ queue, onRetry }) {
  const down = (queue?.connections || []).filter(c => !c.ok)
  const msg = queue?.failed
    ? `auditorr couldn’t read Sonarr’s and Radarr’s queues (${queue.failed}), so stuck downloads aren’t listed here.`
    : queue?.config_error
      ? `auditorr couldn’t read Sonarr’s and Radarr’s queues: ${queue.config_error}`
      : down.length
        ? `${down.map(c => c.name).join(', ')} didn’t answer, so ${down.length === 1 ? 'its queue isn’t' : 'their queues aren’t'} listed here: ${down.map(c => c.message).join(' · ')}`
        : null
  if (!msg) return null
  return (
    <WorkflowWarning>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        <span style={{ flex: 1, minWidth: 240 }}>{msg}</span>
        <Button size="sm" onClick={onRetry}>↻ Retry</Button>
      </div>
    </WorkflowWarning>
  )
}

function QueueSection({ queue, items, clientName, onRetry, onShowRow }) {
  if (!queue || queue.loading) return null
  const stuck = queue.items || []
  const problems = <QueueProblems queue={queue} onRetry={onRetry} />
  if (stuck.length === 0) return problems
  // A count, as every section's figure is. The verdicts are words on each line.
  const meta = plural(stuck.length, 'download')
  const lines = stuck.map(q => {
    const row = triageRowFor(q, items)
    const cmp = queueComparison(q, row)
    return { q, row, cmp, rank: QUEUE_ORDER.indexOf(NOT_AN_UPGRADE.has(cmp) ? 'not_an_upgrade' : q.verdict) }
  })
  // Stable, so the server's title order holds within each kind.
  lines.sort((a, b) => (a.rank < 0 ? QUEUE_ORDER.length : a.rank) - (b.rank < 0 ? QUEUE_ORDER.length : b.rank))
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      <SectionHeading check={null} dot="var(--blue)" title={queueSectionTitle(stuck)} meta={meta}
        desc={`Downloads Sonarr or Radarr is holding and won’t import. auditorr finds each one’s torrent in ${clientName} by its hash and checks whether its videos are already your library’s files, read live each time this page opens.`}
      />
      {problems}
      <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', overflow: 'hidden' }}>
        {lines.map(({ q, row, cmp }) => (
          <QueueRow key={q.key} q={q} clientName={clientName} row={row} cmp={cmp} onShowRow={onShowRow} />
        ))}
      </div>
    </div>
  )
}

function QueueRow({ q, clientName, row, cmp, onShowRow }) {
  const v = queueLabel(q, cmp)
  const season = q.service === 'sonarr' && q.seasons?.length === 1 ? ` · S${String(q.seasons[0]).padStart(2, '0')}` : ''
  const state = QUEUE_STATES[String(q.state || '').toLowerCase()] || q.status || ''
  const t = q.torrent
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 14, padding: '12px 14px', borderBottom: '1px solid var(--border)' }}>
      <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 4 }}>
        <div style={{ ...(q.arr_title ? ITEM_TITLE : MONO_TITLE), overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
          title={q.title}>
          {q.arr_title ? `${q.arr_title}${q.year ? ` (${q.year})` : ''}${season}` : q.title || q.download_id}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          {q.arr_title && q.title && (
            <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text)', overflowWrap: 'anywhere' }}>{q.title}</span>
          )}
          <span style={{ fontSize: 'var(--font-sm)', color: 'var(--text-dim)' }}>
            {q.connection_name}{state ? ` · ${state}` : ''}
          </span>
          {t && (
            <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', overflowWrap: 'anywhere' }}
              title={t.instance_name ? `On ${t.instance_name}` : undefined}>
              {[t.tracker, t.category].filter(Boolean).join(' · ')}
            </span>
          )}
        </div>
        {(q.messages || []).map(m => (
          <span key={m} style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', overflowWrap: 'anywhere' }}>
            “{m}”
          </span>
        ))}
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, marginTop: 2 }}>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexShrink: 0, fontSize: 'var(--font-base)', fontWeight: 600, color: v.color }}>
            <Dot color={v.color} />{v.label}
          </span>
          <span style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', lineHeight: 1.5 }}>
            {queueFinding(q, clientName, row, cmp)}
          </span>
        </div>
      </div>
      {q.verdict === 'not_in_library' && row && (
        <Button onClick={() => onShowRow(row, t?.name)} title="Narrow the list below to this torrent">
          Show the row
        </Button>
      )}
    </div>
  )
}

function TriageRow({ item, color, checked, onToggle, client, onNavigate, pending, rescanned, unconfirmed }) {
  const p = item.parsed || {}
  const seTag = episodeTag(item)
  const filename = (item.rep_path || '').replace(/\\/g, '/').split('/').pop()
  const lib = item.library
  const libQualities = libQualitiesOf(lib)
  const spread = lib?.quality_spread
    ? ` — episodes compared: ${Object.entries(lib.quality_spread).map(([q, n]) => `${n} ${q}`).join(', ')}`
    : ''

  return (
    <div
      onClick={onToggle}
      style={{
        display: 'flex', alignItems: 'flex-start', gap: 12, padding: '10px 14px',
        borderBottom: '1px solid var(--border)', cursor: 'pointer',
        background: checked ? tint('var(--accent)', 2) : 'transparent',
      }}
    >
      <span style={{ paddingTop: 3 }}>
        <Checkbox checked={checked} onChange={onToggle} />
      </span>

      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 8, minWidth: 0 }}>
          <span style={{ ...ITEM_TITLE, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {p.title || filename}{p.year ? ` (${p.year})` : ''}{seTag}
          </span>
          {subsetLabel(item) && (
            <span
              title={item.torrent_files > item.file_count || item.torrent_size > item.total_size
                ? 'This row lists the files that need a verdict. Removing the torrent removes all of it — the second figure.'
                : undefined}
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', flexShrink: 0 }}
            >
              {subsetLabel(item)}
            </span>
          )}
          {/* T5 — the files of this torrent did not agree. The row shows the
              verdict whose action deletes least, and says it is a summary. */}
          {item.verdict_spread && (
            <span
              title={`These files earned different verdicts — ${Object.entries(item.verdict_spread).map(([v, n]) => `${n} ${VERDICT_LABEL[v] || v}`).join(', ')}. The row takes the one whose action deletes least.`}
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--yellow)', flexShrink: 0 }}
            >
              {Object.values(item.verdict_spread).reduce((a, b) => a + b, 0)} files · {Object.keys(item.verdict_spread).length} verdicts
            </span>
          )}
          {unconfirmed && (
            <span
              title={unconfirmed === 'unknown'
                ? `The ${client?.name || 'client'} instance holding this torrent did not answer after the removal, so auditorr cannot say whether it left. It stays here until the next scan.`
                : `auditorr asked ${client?.name || 'the client'} to remove this torrent and it was still listed a moment later. It stays here until the next scan shows what happened.`}
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--yellow)', flexShrink: 0 }}
            >
              removal unconfirmed
            </span>
          )}
          {rescanned && (
            <span
              title="Handed to Sonarr/Radarr. The arr imports on its own schedule, and this row is built from the last audit — it clears once a scan has seen the result."
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--blue)', flexShrink: 0 }}
            >
              import requested
            </span>
          )}
        </div>
        <div title={item.rep_path} style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', opacity: 0.7, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', marginTop: 2 }}>
          {filename}
        </div>

        {/* Evidence line */}
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 5, flexWrap: 'wrap' }}>
          <QualityChip label={p.quality_label} hdr={p.hdr} unknown />
          {libQualities.length > 0 && (
            <>
              <span
                title={`${lib.title}${lib.year ? ` (${lib.year})` : ''}${lib.filename ? ' — ' + lib.filename : ''}${spread}`}
                style={{ fontSize: 'var(--font-sm)', color: 'var(--text-dim)' }}
              >
                vs library{lib.year ? ` (${lib.year})` : ''}
              </span>
              {libQualities.map(q => (
                <QualityChip key={q} label={q} hdr={libQualities.length === 1 ? lib.hdr : ''} dim unknown />
              ))}
            </>
          )}
          {/* T2 — more than one instance holds this title. The row names them and
              says which one an import goes to, rather than picking silently. */}
          {lib?.others?.length > 0 && (
            <span
              title={`${lib.others.length + 1} ${lib.service} instances hold this title. Retry import and force import go to ${lib.connection_name || 'the best match'}${lib.quality_name ? ` (${lib.quality_name})` : ''}. ${lib.others.map(o => `${o.name || o.connection_id} ${o.quality_name ? `holds ${o.quality_name}` : 'holds it too'}`).join('; ')}.`}
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--yellow)', opacity: 0.9 }}
            >
              on {lib.connection_name || lib.service} · also {lib.others.map(o => o.name || o.connection_id).join(', ')}
            </span>
          )}
          {/* T9 — the evidence this verdict's copy asserts as a generality. */}
          {item.verdict === 'dead_registration' && (item.alive_library || item.alive_sibling) && (
            <span
              title="Where this registration's data is still alive — why removing just the registration loses nothing"
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--green)', opacity: 0.9 }}
            >
              alive in {[item.alive_library && 'your library', item.alive_sibling && 'a seeding cross-seed'].filter(Boolean).join(' and ')}
            </span>
          )}
          {item.tracker_msg && (
            <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--red)', opacity: 0.9 }}>
              “{item.tracker_msg}”
            </span>
          )}
          {item.tracker_health === 'not_working' && !item.tracker_msg && (
            <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--yellow)', opacity: 0.8 }}>tracker not responding</span>
          )}
          {/* An unfinished download is not-imported by definition, so it used
              to sit here as junk. Known-incomplete torrents are filtered out
              server-side; these two cases are the ones that still reach the
              page, and they say why rather than being hidden. */}
          {item.completion_unknown && (
            <span
              title="The torrent client exposed no completion field for this torrent, so auditorr cannot tell whether the payload is finished. Check it in the client before deleting anything."
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--yellow)', opacity: 0.9 }}
            >
              completion unknown
            </span>
          )}
          {item.status === 'Downloading' && !item.completion_unknown && (
            <span
              title="Still downloading — the files are incomplete and will grow. Nothing here needs a verdict yet."
              style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--sans)', color: 'var(--blue)', opacity: 0.9 }}
            >
              downloading
            </span>
          )}
          {item.is_duplicate && (
            <Button size="chip" tone="var(--purple)"
              onClick={e => { e.stopPropagation(); onNavigate && onNavigate({ tab: 'dedupe' }) }}
              title="A byte-identical copy exists on disk — open the Dedupe workflow to hardlink it and reclaim the space (lossless)"
            >
              Dedupe ↗
            </Button>
          )}
          {/* The reactive counterpart to a trump PM: a tracker dropping an
              imported torrent is often a trump the user never saw (TR16). */}
          {item.verdict === 'dead_seed' && (
            <Button size="chip" tone="var(--green)"
              onClick={e => { e.stopPropagation(); onNavigate && onNavigate({ tab: 'trumped', oldTitle: item.name || torrentSearchName(item) }) }}
              title="If the tracker trumped this release, the Trumped workflow removes every cross-seed of it and grabs the replacement"
            >
              Trumped? ↗
            </Button>
          )}
        </div>
      </div>

      {/* Fixed-width trailing columns so every row lines up vertically —
          no minWidth stretching, and the arr-link slot is always rendered
          even when empty. */}
      <div style={{ flexShrink: 0, textAlign: 'right', width: 110 }}>
        {/* The number a delete touches: the whole torrent once verify knows it (T5). */}
        <div style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text)' }}>{formatBytes(item.torrent_size ?? item.total_size)}</div>
        <div title={(item.trackers || []).join(', ')} style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {(item.trackers || [])[0] || <span style={{ fontFamily: 'var(--sans)' }}>no tracker</span>}{item.trackers?.length > 1 ? ` +${item.trackers.length - 1}` : ''}
        </div>
      </div>

      {/* Earnings — the keep/delete tiebreaker. Seeding time matters more
          than per-torrent ratio on private trackers: it decides whether
          deleting now means a hit-and-run. Live-only data: pulses until
          this row's verification batch answers. */}
      <div style={{ flexShrink: 0, textAlign: 'right', width: 100 }}>
        {pending ? (
          <div title="Verifying with the torrent client…"
            style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', animation: 'triagePulse 1.4s ease-in-out infinite' }}>
            ···
          </div>
        ) : (
          <>
            <div style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: item.uploaded > 0 ? 'var(--green)' : 'var(--text-dim)' }}>
              {item.uploaded != null ? `↑ ${formatBytes(item.uploaded)}` : '—'}
            </div>
            {item.seeding_time != null && (
              <div title="Total time seeding — check your tracker's hit-and-run rules before deleting"
                style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', marginTop: 2 }}>
                seeded {formatDuration(item.seeding_time)}
              </div>
            )}
            {addedAgeLabel(item.added_on) && (
              <div title="When your client added this torrent"
                style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', marginTop: 2 }}>
                {addedAgeLabel(item.added_on)}
              </div>
            )}
          </>
        )}
      </div>

      {/* 72, the width "sonarr ↗" takes as a chip. At 58 it overflowed into the
          earnings column — invisibly, until the chip's hairline rendered. */}
      <span style={{ flexShrink: 0, width: 72, display: 'flex', justifyContent: 'flex-end' }}>
        {lib?.arr_url && (
          <Button size="chip" tone={lib.service === 'radarr' ? 'var(--yellow)' : 'var(--blue)'}
            href={lib.arr_url} target="_blank" rel="noopener noreferrer"
            onClick={e => e.stopPropagation()}
            title={`Open in ${lib.service}`}
            style={{ marginTop: 2, alignSelf: 'flex-start' }}
          >
            {lib.service} ↗
          </Button>
        )}
      </span>
    </div>
  )
}

// Rows already acted on, by item key. Module-level on purpose: it has to
// outlive the component. The report is rebuilt from the *last audit*, so
// leaving Triage and coming back re-fetched rows the user had just deleted or
// excluded — they reappeared, looking like the action had failed, and stayed
// until a scan. Cleared when an audit lands, which is the point the server's
// own answer becomes correct.
const DISMISSED = new Set()

export default function Triage({ onNavigate, cleanupCount, initialSearch, onGone }) {
  const toast = useToast()
  // Every row that leaves the list goes through one of these two, so the sidebar
  // badge drops with it (`countRules.js`). `reportGone` alone is for what live
  // verification found: the next visit finds it again. `dismiss` is for what the
  // user did, which no re-read of the last audit would show.
  const reportGone = useCallback(rows => {
    if (rows.length) onGone?.(rows.map(i => [itemKey(i), i.verdict === 'dead_seed']))
  }, [onGone])
  const dismiss = useCallback(rows => {
    rows.forEach(i => DISMISSED.add(itemKey(i)))
    reportGone(rows)
  }, [reportGone])
  const [report,   setReport]   = useState(null)
  const [loading,  setLoading]  = useState(true)
  const [error,    setError]    = useState(null)
  const [selected, setSelected] = useState(() => new Set())
  const [busy,     setBusy]     = useState(null)   // 'rescan' | 'force' | 'exclude' | 'delete' | null
  // Items handed to Sonarr/Radarr this session. Deleting or excluding drops the
  // row immediately, but a retried import cannot: the arr imports on its own schedule
  // and tells us nothing, and the row is built from audit-time data anyway. So
  // the row stays and says so, rather than looking like the click did nothing.
  const [rescanned, setRescanned] = useState(() => new Set())
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [confirmExclude, setConfirmExclude] = useState(false)
  // The dialogs a bar button or the season card steps through, one at a time,
  // each with how many it started with (for "2 of 3"). Actions live in the bar,
  // never as row chips, which the design system doesn't have.
  // T22 — one pack row per season to replace.
  const [replaceQueue, setReplaceQueue] = useState([])
  const [replaceTotal, setReplaceTotal] = useState(0)
  // T26 — the rows Force import over … is stepping through.
  const [forceQueue, setForceQueue] = useState([])
  const [forceTotal, setForceTotal] = useState(0)
  // T25 — one season-pack target per season to find a pack for.
  const [packQueue, setPackQueue] = useState([])
  const [packTotal, setPackTotal] = useState(0)
  // Cross-seed groups resolved live when the delete modal opens, keyed by the
  // item's registration → [{reg, hash, instance_id, name, tracker, seeding_time…}].
  const [groups,    setGroups]    = useState({})
  const [scopes,    setScopes]    = useState({})   // itemKey → 'one' | 'all'
  const [resolving, setResolving] = useState(false)
  const [resolveError, setResolveError] = useState(null)
  // What resolve_groups said about the answer as a whole:
  // { checked, unknown_listings, bounded, missing }.
  const [groupsMeta, setGroupsMeta] = useState(null)
  // A 409 `registration_ambiguous` — a selected torrent registered on more than
  // one instance, which the server will not guess between (S05).
  const [ambiguity, setAmbiguity] = useState(null)
  // Rows a removal could not confirm left the client, by item key →
  // 'still_listed' | 'unknown' (S09). They stay, and say so, until the audit.
  const [unconfirmed, setUnconfirmed] = useState({})

  const [client, setClient] = useState(null)   // { name: 'qBittorrent'|'qui' }
  const [clientDeleteAllowed, setClientDeleteAllowed] = useState(false)

  // Phase 2 — live tracker verification. The report renders instantly from
  // audit-time data; hashes are then re-checked against the torrent client in
  // sequential batches and the rows updated in place.
  // null | { running, done, total, removed, failed: string|null }
  const [verify, setVerify] = useState(null)
  const verifyGen = useRef(0)   // bumped to cancel a superseded verify loop

  // T28 — the arrs' stuck downloads, read live once the report has painted, as
  // verify is: Triage's GET stays at zero client calls. null (not asked yet) |
  // { loading: true } | the endpoint's answer | { failed: message }.
  const [queue, setQueue] = useState(null)
  const queueGen = useRef(0)
  const loadQueue = useCallback(() => {
    const gen = ++queueGen.current
    setQueue({ loading: true })
    api.triageQueue()
      .then(r => { if (gen === queueGen.current) setQueue(r) })
      .catch(e => { if (gen === queueGen.current) setQueue({ failed: e.message }) })
  }, [])

  // Fold one batch of live details into the report: recovered torrents drop,
  // verdicts re-resolve via their phase-1 alternatives, live stats fill in.
  // Returns the keys of dropped (recovered) rows — computed purely from the
  // batch inputs so the state updater stays side-effect free.
  //
  // T10 — `found: false` is the client saying the torrent is gone since the
  // audit, and the row drops. **No entry at all is "could not ask"**: the row
  // keeps its audit-time verdict, re-resolved as it always was, but is not
  // marked verified — it used to be, which told the user a torrent the client
  // no longer held had been checked.
  const applyDetails = useCallback((batchItems, details) => {
    // Live details are keyed by registration (S05).
    const goneKeys = new Set(batchItems.filter(it => details[regKey(it)]?.found === false).map(itemKey))
    const recoveredKeys = new Set(
      batchItems
        .filter(it => !goneKeys.has(itemKey(it))
          && verdictUnder(it, (details[regKey(it)] || {}).tracker_health || 'unknown') == null)
        .map(itemKey)
    )
    const batchKeys = new Set(batchItems.map(regKey))
    setReport(r => {
      if (!r) return r
      const items = []
      for (const it of r.items) {
        if (!it.hash || !batchKeys.has(regKey(it))) { items.push(it); continue }
        const det = details[regKey(it)]
        if (det?.found === false) continue   // gone from the client since the audit
        const health = det?.tracker_health || 'unknown'
        const verdict = verdictUnder(it, health)
        if (verdict == null) continue   // recovered — re-registered on its tracker
        items.push({
          ...it,
          verdict,
          verified:       !!det,
          tracker_health: health,
          tracker_msg:    det?.tracker_msg || it.tracker_msg,
          uploaded:       det?.uploaded ?? null,
          ratio:          det?.ratio ?? null,
          seeding_time:   det?.seeding_time ?? null,
          added_on:       det?.added_on ?? null,
          torrent_size:   det?.size ?? it.torrent_size ?? null,
        })
      }
      return { ...r, items }
    })
    const droppedKeys = new Set([...goneKeys, ...recoveredKeys])
    if (droppedKeys.size > 0) {
      reportGone(batchItems.filter(it => droppedKeys.has(itemKey(it))))
      setSelected(prev => {
        if (![...droppedKeys].some(k => prev.has(k))) return prev
        const next = new Set(prev)
        droppedKeys.forEach(k => next.delete(k))
        return next
      })
    }
    return { recovered: recoveredKeys.size, gone: goneKeys.size }
  }, [reportGone])

  const runVerify = useCallback(async (targets) => {
    const gen = ++verifyGen.current
    targets = (targets || []).filter(i => i.hash)
    if (targets.length === 0) { setVerify(null); return }
    setVerify({ running: true, done: 0, total: targets.length, removed: 0, failed: null })
    let removed = 0, gone = 0
    for (let off = 0; off < targets.length; off += VERIFY_CHUNK) {
      const batch = targets.slice(off, off + VERIFY_CHUNK)
      let resp
      try {
        resp = await api.triageVerify(batch.map(i => ({ hash: i.hash, instance_id: i.instance_id })))
      } catch (e) {
        if (gen !== verifyGen.current) return
        setVerify(v => ({ ...(v || {}), running: false, failed: e.message }))
        return
      }
      if (gen !== verifyGen.current) return   // superseded by a refresh/unmount
      const outcome = applyDetails(batch, resp.details || {})
      removed += outcome.recovered
      gone += outcome.gone
      const done = Math.min(off + batch.length, targets.length)
      setVerify({ running: done < targets.length, done, total: targets.length, removed, failed: null })
    }
    if (removed > 0) {
      toast(`${removed} torrent${removed !== 1 ? 's' : ''} re-registered on its tracker since the last audit — removed from the list`, 'info')
    }
    if (gone > 0) {
      toast(`${gone} torrent${gone !== 1 ? 's are' : ' is'} no longer in your client since the last audit — removed from the list`, 'info')
    }
  }, [applyDetails, toast])

  const load = useCallback(() => {
    setLoading(true)
    setError(null)
    setSelected(new Set())
    setVerify(null)
    setRescanned(new Set())
    setUnconfirmed({})
    verifyGen.current++   // cancel any in-flight verification
    api.triageReport()
      .then(r => {
        // Drop anything acted on since the last audit — the server cannot know
        // yet, because its answer is that audit.
        const kept = (r?.items || []).filter(i => !DISMISSED.has(itemKey(i)))
        const rep  = { ...r, items: kept }
        setReport(rep)
        runVerify(kept)
      })
      .catch(e => setError(e.message))
      .finally(() => { setLoading(false); loadQueue() })
    api.getConfig().then(cfg => {
      const isQui = cfg.TORRENT_SOURCE === 'qui'
      const host = isQui ? cfg.QUI_HOST : cfg.QB_HOST
      setClient(host ? { name: isQui ? 'qui' : 'qBittorrent' } : null)
      setClientDeleteAllowed(!!cfg.ALLOW_CLIENT_DELETE)
    }).catch(() => {})
  }, [runVerify, loadQueue])

  useEffect(() => {
    load()
    return () => { verifyGen.current++; importGen.current++; queueGen.current++ }   // stop polling after unmount
  }, [load])

  // Phase 1 answers from the *last audit's* stored rows, so a fix that changes
  // the filesystem — a rescan that imports, a delete — cannot show up until a
  // scan has run. Hooking the audit-complete event is therefore the only thing
  // that actually clears those rows; the actions themselves nudge the watchdog
  // so that scan comes within a cooldown rather than at the next scheduled one.
  useAuditComplete(useCallback(() => { DISMISSED.clear(); SWITCHED.clear(); load() }, [load]))

  const items = report?.items || []
  // The sections, the select-alls and the action bar all work from the rows the
  // filter shows. The season card, retry-verify and a replace's siblings keep
  // using every row: they are about a season or a batch, not what is on screen.
  const [filters, setFilters, { visible, unknownHidden }] = useListFilters('auditorr_filters_triage', FILTER_FIELDS, items, initialSearch)
  const visibleKeys = useMemo(() => visible.map(itemKey), [visible])
  usePruneSelection(visibleKeys, setSelected)

  // T28 — a stuck download that isn't imported is a Triage row: narrow the list
  // to it alone, by the torrent's name where its path holds that, and bring the
  // list into view.
  const filterBarRef = useRef(null)
  const showRow = useCallback((row, torrentName) => {
    const q = torrentName && (row.rep_path || '').includes(torrentName) ? torrentName : (row.rep_path || torrentSearchName(row))
    setFilters({ ...emptyFilterState(FILTER_FIELDS), q })
    requestAnimationFrame(() => filterBarRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }))
  }, [setFilters])
  // The page holds the largest `_TRIAGE_GROUP_CAP` rows, so a filter searches
  // those only. "Size under 5 GB" over a cut-off list is the smallest of the
  // largest, and the count must not read as everything there is.
  const unloaded = report?.truncated && report.total != null ? Math.max(0, report.total - report.shown) : 0
  const byVerdict = useMemo(() => {
    const m = {}
    for (const v of VERDICTS) m[v.key] = []
    for (const item of visible) (m[item.verdict] || (m[item.verdict] = [])).push(item)
    // Largest-first within each verdict — keeps ordering stable when live
    // verification moves an item into a different bucket.
    for (const k of Object.keys(m)) m[k].sort((a, b) => b.total_size - a.total_size)
    return m
  }, [visible])
  const switches = useMemo(() => seasonSwitches(items), [items])

  const selectedItems = useMemo(() => visible.filter(i => selected.has(itemKey(i))), [visible, selected])
  // What an action on the selection touches: each torrent in full where the row
  // knows it (T5) — `torrent_size` arrives with verify, `torrent_files` with the audit.
  const selectedSize  = selectedItems.reduce((s, i) => s + (i.torrent_size ?? i.total_size), 0)
  const selectedFiles = selectedItems.reduce((s, i) => s + Math.max(i.torrent_files || 0, i.file_count || 0), 0)

  const toggle = useCallback(key => {
    setSelected(prev => {
      const next = new Set(prev)
      next.has(key) ? next.delete(key) : next.add(key)
      return next
    })
  }, [])

  const toggleSection = useCallback((sectionItems) => {
    setSelected(prev => {
      const keys = sectionItems.map(itemKey)
      const allIn = keys.every(k => prev.has(k))
      const next = new Set(prev)
      keys.forEach(k => allIn ? next.delete(k) : next.add(k))
      return next
    })
  }, [])

  // Items deletable through the client need a torrent hash; path-keyed
  // entries (hash unknown) can only be handled manually.
  const deletableItems = selectedItems.filter(i => i.hash)

  // Superseded items are the only ones a force import applies to — the rest
  // have no library file to replace. Of those, only same-quality ones qualify;
  // the action is absent rather than disabled for the others, because the rows
  // already sit under a "lower than library" heading that says why.
  const forceImportItems = selectedItems.filter(i => i.verdict === 'superseded' && canForceImport(i))

  // Absent, like the two above, when nothing selected is a row the arr's own
  // import could take.
  const retryItems = selectedItems.filter(canRetryImport)

  // T26 — never in bulk: the button steps through these one dialog at a time,
  // each reading its own files live before its own confirm.
  const forceOverItems = selectedItems.filter(canForceOver)
  const startForceOver = () => {
    setForceQueue(forceOverItems)
    setForceTotal(forceOverItems.length)
  }
  const leaveForceQueue = item => setForceQueue(q => q.filter(i => itemKey(i) !== itemKey(item)))

  // T22 — one dialog per season among the selected pack rows, opened on the
  // season's pick where it's selected, as the season card opens it.
  const replaceSeasons = useMemo(() => {
    const bySeason = new Map()
    for (const i of selectedItems) {
      if (!canReplace(i) || !isPack(i)) continue
      if (!bySeason.has(i.season_key) || i.reg === i.season_pick) bySeason.set(i.season_key, i)
    }
    return [...bySeason.values()]
  }, [selectedItems])
  const openReplace = rows => { setReplaceQueue(rows); setReplaceTotal(rows.length) }
  const leaveReplaceQueue = key => setReplaceQueue(q => q.filter(i => i.season_key !== key))

  // T25 — one dialog per season among the selected dead seeds, with the
  // singles' trackers merged, as the season card merges them. A season whose
  // pack is selected too goes to the replace instead.
  const findSeasons = useMemo(() => {
    const replacing = new Set(replaceSeasons.map(i => i.season_key))
    const bySeason = new Map()
    for (const i of selectedItems) {
      const target = seasonPackTarget(i)
      const key = seasonKeyOf(i)
      if (!target || replacing.has(key)) continue
      const seen = bySeason.get(key)
      bySeason.set(key, seen
        ? { ...seen, trackers: [...new Set([...seen.trackers, ...target.trackers])] }
        : { ...target, key })
    }
    return [...bySeason.values()]
  }, [selectedItems, replaceSeasons])
  const openFind = targets => { setPackQueue(targets); setPackTotal(targets.length) }
  const leavePackQueue = key => setPackQueue(q => q.filter(t => t.key !== key))

  // Same shape as forceImportItems: the action applies to the rows it makes
  // sense for, and is absent when the selection holds none of them.
  const excludableItems = selectedItems.filter(canExclude)
  const excludePatterns = useMemo(
    () => [...new Set(excludableItems.flatMap(i => i.exclusion_patterns))],
    [excludableItems])

  // A mixed selection says what it left out and why — a row that silently
  // drops out of an action is the thing this page is built not to do.
  const excludeSkippedNote = useMemo(() => {
    const skipped = selectedItems.filter(i => !canExclude(i))
    if (skipped.length === 0) return null
    const lead = `${skipped.length} selected row${skipped.length !== 1 ? 's are' : ' is'} not included`
    return skipped.every(i => i.verdict === 'dead_registration')
      ? `${lead}: a dead registration is one your tracker dropped, but the files under it belong to a cross-seed that is still seeding. Hiding the file would not retire the registration — removing it from your client is what does.`
      : `${lead}.`
  }, [selectedItems])

  // Resolve each selected torrent's live cross-seed group — everything removing
  // it touches, and who else holds each file — so the modal can offer "this
  // torrent only" or the whole group and show, per torrent, the file decision
  // the server will hold the removal to.
  const resolveGroups = useCallback(async () => {
    setResolveError(null)
    setAmbiguity(null)
    setResolving(true)
    try {
      // Registrations, not hashes: the server refuses a hash two instances hold
      // unless it is told which.
      const resp = await api.triageResolveGroups(
        deletableItems.map(i => ({ hash: i.hash, instance_id: i.instance_id })))
      setGroups(resp.groups || {})
      setGroupsMeta({ checked: resp.checked !== false, unknown_listings: resp.unknown_listings || 0,
                      bounded: !!resp.bounded, missing: resp.missing || [] })
    } catch (e) {
      if (e.code === 'registration_ambiguous') setAmbiguity(e.data)
      setResolveError(e.message)
      setGroups({})
      setGroupsMeta(null)
    }
    setResolving(false)
  }, [deletableItems])

  const openConfirm = useCallback(() => {
    setConfirmOpen(true)
    setGroups({})
    setGroupsMeta(null)
    setScopes(() => {
      const m = {}
      for (const i of deletableItems) m[itemKey(i)] = defaultScope(i)
      return m
    })
    resolveGroups()
  }, [deletableItems, resolveGroups])

  const setItemScope = useCallback((key, scope) => {
    setScopes(prev => ({ ...prev, [key]: scope }))
  }, [])

  const setAllScopes = useCallback((scope) => {
    setScopes(() => {
      const m = {}
      for (const i of deletableItems) m[itemKey(i)] = scope
      return m
    })
  }, [deletableItems])

  // The removal the modal is about to post, and everything it shows: the deduped
  // torrents honouring each row's scope ('all' pulls the whole group, 'one' the
  // recorded torrent), each one's file decision, and the groups as shown — which
  // the server binds the removal to. A torrent no longer in the client has
  // nothing to remove. A resolve that failed keeps every file.
  const removalPlan = useMemo(() => {
    const checked = !resolveError && groupsMeta?.checked !== false
    // Keyed by registration throughout (S05) — `shares_with` names registrations,
    // so the removal set it is tested against has to as well.
    const byReg = new Map(), members = new Map(), shown = {}
    for (const item of deletableItems) {
      const grp = groups[regKey(item)] || []
      if (!resolveError && grp.length === 0) continue
      shown[regKey(item)] = grp.map(regKey)
      grp.forEach(m => members.set(regKey(m), m))
      if ((scopes[itemKey(item)] || 'one') === 'all' && grp.length > 0) {
        for (const m of grp) byReg.set(regKey(m), { hash: m.hash, instance_id: m.instance_id })
      } else {
        byReg.set(regKey(item), { hash: item.hash, instance_id: item.instance_id })
      }
    }
    const removal = new Set(byReg.keys())
    const files = {}
    for (const k of removal) {
      files[k] = resolveError ? { files: 'keep', reason: 'unknown' } : fileDecision(members.get(k), removal, checked)
    }
    return { items: [...byReg.values()], removal, files, groups: shown, checked }
  }, [deletableItems, groups, groupsMeta, scopes, resolveError])

  // ── Rescan follow-through ──────────────────────────────────────────────────
  //
  // A rescan is the one action whose result arrives from outside auditorr: the
  // command hands the file to Sonarr/Radarr, which imports on its own schedule
  // and tells us nothing. The arr's own file id is the honest signal that it
  // landed — the same one force_import confirms with, and for the same reason
  // (the command status is not trustworthy). So: snapshot, then watch it move.
  //
  // Cheap by construction — one arr call per selected row, a handful of polls,
  // and it stops the moment every row has answered.
  const importGen = useRef(0)

  //
  // T11 — a Sonarr row is watched by its own episodes, not the whole series: the
  // series' file ids move whenever Sonarr imports any episode of it, so a busy
  // series used to retire rows whose file never landed. `episodes` is every
  // video's episode when they all name one; without it the row's season is watched.
  const descriptorsFor = items => items.map(i => {
    const d = { key: itemKey(i), service: i.library.service,
                connection_id: i.library.connection_id, arr_id: i.library.arr_id }
    if (i.library.service === 'sonarr' && i.parsed?.season != null) {
      d.season = i.parsed.season
      if (i.episodes?.length) d.episodes = i.episodes
    }
    return d
  })

  const snapshotFileIds = useCallback(async items => {
    try {
      const resp = await api.importCheck(descriptorsFor(items))
      const m = {}
      for (const r of resp.results || []) if (r.checked) m[r.key] = JSON.stringify(r.file_id ?? null)
      return m
    } catch (_) {
      return null   // no baseline, so no watch — the audit still clears the row
    }
  }, [])

  const watchForImport = useCallback(async (items, baseline) => {
    const gen = ++importGen.current
    let waiting = items.filter(i => itemKey(i) in baseline)
    for (let attempt = 0; attempt < 20 && waiting.length; attempt++) {
      await new Promise(r => setTimeout(r, 6000))
      if (gen !== importGen.current) return          // superseded or unmounted
      let resp
      try { resp = await api.importCheck(descriptorsFor(waiting)) } catch (_) { return }
      if (gen !== importGen.current) return
      // Only a *checked* answer that differs from the baseline counts. An arr
      // that could not be reached reports checked:false, which must never read
      // as "the file changed" and retire a row that is still a problem.
      const landed = new Set((resp.results || [])
        .filter(r => r.checked && JSON.stringify(r.file_id ?? null) !== baseline[r.key])
        .map(r => r.key))
      if (landed.size) {
        dismiss(waiting.filter(i => landed.has(itemKey(i))))
        setReport(r => ({ ...r, items: (r?.items || []).filter(i => !landed.has(itemKey(i))) }))
        toast(`${landed.size} import${landed.size === 1 ? '' : 's'} confirmed by Sonarr/Radarr`, 'success')
        waiting = waiting.filter(i => !landed.has(itemKey(i)))
      }
    }
  }, [toast, dismiss])

  // S09 — only rows whose own torrent the client no longer lists leave the page.
  // A removal reports what it *submitted*; the server looks afterwards and says
  // per torrent `removed`, `already_gone`, `still_listed`, or `unknown` (its
  // instance did not answer). The rest stay, with a chip, until the audit lands.
  // A row removed as another row's cross-seed leaves too.
  // Outcomes are per **registration** (S05): the same torrent still registered
  // on another instance no longer reads as this row's removal being unconfirmed.
  const finishRemoval = (resp, failure) => {
    const outcomes = resp.outcomes || {}
    const left = new Set(Object.keys(outcomes).filter(k => outcomes[k] === 'removed' || outcomes[k] === 'already_gone'))
    const removed = (report?.items || []).filter(i => i.hash && left.has(regKey(i)))
    const keys = new Set(removed.map(itemKey))
    dismiss(removed)
    setReport(r => ({ ...r, items: (r?.items || []).filter(i => !keys.has(itemKey(i))) }))
    setSelected(prev => new Set([...prev].filter(k => !keys.has(k))))
    const stuck = deletableItems.filter(i => outcomes[regKey(i)] === 'still_listed' || outcomes[regKey(i)] === 'unknown')
    if (stuck.length) {
      setUnconfirmed(prev => ({ ...prev, ...Object.fromEntries(stuck.map(i => [itemKey(i), outcomes[regKey(i)]])) }))
    }
    const parts = [`${resp.removed ?? 0} torrent${resp.removed !== 1 ? 's' : ''} removed from ${client?.name || 'the client'}`]
    if (resp.files_deleted) parts.push(`${resp.files_deleted} with files deleted`)
    if (resp.files_kept)    parts.push(`${resp.files_kept} with files kept`)
    if (stuck.length)       parts.push(`${stuck.length} not confirmed`)
    toast(failure ? `${failure} — ${parts.join(' · ')}` : parts.join(' · '),
          failure ? 'error' : stuck.length ? 'warning' : 'success')
  }

  const handleClientDelete = async () => {
    setBusy('delete')
    const plan = removalPlan
    try {
      // A resolve that failed could not check what else uses these files, so the
      // removal keeps every one of them, as the modal said before confirm.
      // Otherwise the plan binds: the server resolves again and refuses
      // (409 plan_changed) if a group or a file decision moved towards deleting.
      const resp = resolveError
        ? await api.removeTorrents(plan.items, false)
        : await api.removeTorrents(plan.items, 'auto', {
            seeds:  Object.keys(plan.groups),
            groups: plan.groups,
            files:  Object.fromEntries(Object.entries(plan.files).map(([h, d]) => [h, d.files])),
          })
      finishRemoval(resp)
      setConfirmOpen(false)
    } catch (e) {
      if (e.code === 'plan_changed') {
        // Re-show: the modal stays open on a fresh answer, with the scopes kept.
        toast(e.message, 'warning')
        setBusy(null)
        resolveGroups()
        return
      }
      if (e.code === 'registration_ambiguous') {
        // Nothing was removed; the modal says which instances and why.
        setAmbiguity(e.data)
        setBusy(null)
        return
      }
      if (e.data?.outcomes) finishRemoval(e.data, e.message)
      else toast(e.message, 'error')
    }
    setBusy(null)
  }

  const handleRescan = async () => {
    setBusy('rescan')
    const sonarrPaths = []
    const radarrPaths = []
    for (const item of retryItems) {
      const svc = item.library?.service
      if (svc === 'radarr') radarrPaths.push(item.rep_path)
      else if (svc === 'sonarr') sonarrPaths.push(item.rep_path)
      else { sonarrPaths.push(item.rep_path); radarrPaths.push(item.rep_path) }
    }
    // Snapshot the arr's file ids *before* the scan command, so the watcher
    // below has something to compare against. Only items matched to a library
    // entry can be watched; the rest fall back to clearing on the next audit.
    const watchable = retryItems.filter(
      i => i.library?.arr_id != null && i.library?.connection_id && i.library?.service)
    const baseline = watchable.length ? await snapshotFileIds(watchable) : null
    let ok = 0
    const results = []
    const collect = r => { results.push(...(r?.results || [])); ok++ }
    try { if (sonarrPaths.length) { collect(await api.sonarrRescan(sonarrPaths)) } } catch (e) { toast(e.message, 'error') }
    try { if (radarrPaths.length) { collect(await api.radarrRescan(radarrPaths)) } } catch (e) { toast(e.message, 'error') }
    if (ok > 0) {
      const rejected = results.filter(r => (r.rejections || []).length > 0)
      if (rejected.length === 0) {
        // Mark the whole submitted batch rather than matching results back to
        // rows: the arr reports per *scan target*, which is the release folder
        // or the file itself, not the rep_path that was sent.
        const keys = retryItems.map(itemKey)
        setRescanned(prev => new Set([...prev, ...keys]))
        toast('Import requested from Sonarr/Radarr — watching for it to land', 'success')
        if (baseline) watchForImport(watchable, baseline)
      } else if (rejected.length === results.length) {
        toast(`Nothing will import — ${rejectionSummary(rejected)}`, 'error')
      } else {
        toast(`${results.length - rejected.length} scanning · ${rejected.length} refused — ${rejectionSummary(rejected)}`, 'warning')
      }
    }
    setBusy(null)
  }

  // "Import Anyway" — the only way past the arr's upgrade/revision specs, which
  // a same-quality trump replacement can never satisfy. Replaces the library
  // file, so it is deliberately restricted to same-quality items.
  const handleForceImport = async () => {
    setBusy('force')
    try {
      const resp = await api.forceImport(forceImportItems.map(i => ({
        key:           itemKey(i),
        service:       i.library.service,
        connection_id: i.library.connection_id,
        arr_id:        i.library.arr_id,
        // T21 — only the episodes that are the library's quality. A pack's
        // other episodes may be lower, and forcing those writes a downgrade.
        paths:         i.library.force_paths || i.paths,
      })))
      const done   = new Set((resp.results || []).filter(r => r.imported).map(r => r.key))
      const failed = (resp.results || []).filter(r => !r.imported)
      if (done.size) {
        toast(`Imported ${done.size} of ${resp.requested} — the library file was replaced`, 'success')
        dismiss(forceImportItems.filter(i => done.has(itemKey(i))))
        setReport(r => ({ ...r, items: (r?.items || []).filter(i => !done.has(itemKey(i))) }))
        setSelected(new Set())
      }
      if (failed.length) toast(failed[0].message || 'Import did not complete', 'error')
    } catch (e) {
      toast(e.message, 'error')
    }
    setBusy(null)
  }

  // T22 — what a replace did, said once. Its row goes only when every confirmed
  // file landed: that's when the next scan finds it imported. The other pack and
  // the torrents behind the old files stay, because nothing left the client;
  // the scan the server nudged lists them under what they now are.
  const handleReplaced = (resp, pack) => {
    leaveReplaceQueue(pack.season_key)
    const { replaced = [], pending = [], dropped = [] } = resp
    const skipped = dropped.length ? ` ${dropped.join(', ')} skipped: no longer safe to replace.` : ''
    if (replaced.length && !pending.length) {
      toast(`Replaced ${replaced.join(', ')} with ${packName(pack)}. The next scan lists what no longer supplies your library.${skipped}`, 'success')
      dismiss([pack])
      if (seasonKeyOf(pack)) SWITCHED.add(seasonKeyOf(pack))
      setReport(r => ({ ...r, items: (r?.items || []).filter(i => itemKey(i) !== itemKey(pack)) }))
    } else if (replaced.length) {
      toast(`Replaced ${replaced.join(', ')}. ${pending.join(', ')} not confirmed yet — check Activity in Sonarr.${skipped}`, 'warning')
    } else {
      toast(`Sonarr accepted the import, but ${pending.join(', ')} hasn't changed yet — check Activity → Queue there.${skipped}`, 'warning')
    }
  }

  // T26 — the same answer for one release forced over one file, then the next
  // row's dialog. No season is switched: a single episode says nothing about
  // the rest of its season.
  const handleForced = (resp, item) => {
    leaveForceQueue(item)
    const arr = item.library?.connection_name || (item.library?.service === 'radarr' ? 'Radarr' : 'Sonarr')
    const { replaced = [], pending = [] } = resp
    if (replaced.length) {
      toast(`Force imported ${packName(item)} into ${replaced.join(', ')}. The next scan lists the torrent still holding the old file.`, 'success')
      dismiss([item])
      setReport(r => ({ ...r, items: (r?.items || []).filter(i => itemKey(i) !== itemKey(item)) }))
      setSelected(prev => new Set([...prev].filter(k => k !== itemKey(item))))
    } else {
      toast(`${arr} accepted the import, but its file for ${pending.join(', ')} hasn't changed yet — check Activity → Queue there.`, 'warning')
    }
  }

  const handleExclude = async () => {
    setBusy('exclude')
    try {
      const resp = await api.excludePatterns(excludePatterns)
      toast(resp.message || `Added ${resp.added} exclusion rules`,
            resp.refused ? 'warning' : 'success')
      // Only the rows an exclusion actually covers leave; a dead registration
      // in the same selection was never part of this action.
      const keys = new Set(excludableItems.map(itemKey))
      dismiss(excludableItems)
      setReport(r => ({ ...r, items: (r?.items || []).filter(i => !keys.has(itemKey(i))) }))
      setSelected(prev => new Set([...prev].filter(k => !keys.has(k))))
      setConfirmExclude(false)
    } catch (e) {
      toast(e.message, 'error')
    }
    setBusy(null)
  }

  // One-click exclude for a suggested junk category. The real exclusion
  // applies on the next audit, so drop the matching rows now (by the
  // suggestion's lowercase match substrings) to clear the reminder.
  //
  // No confirm step here, deliberately: the chip *is* the pattern — it shows
  // `ext:sfv` / `contains:sample` on its face before you click it, which is
  // what the confirm dialog exists to do for a constructed path. These are
  // typed rules, never raw paths, so no metacharacter can break them
  // (measured — ROADMAP §0.5); the caps still apply, hence the refusal path.
  const handleSuggestionExclude = async (sugg) => {
    setBusy('suggest')
    try {
      const resp = await api.excludePatterns(sugg.patterns)
      toast(resp.refused
        ? resp.message
        : `Excluding ${sugg.patterns.join(', ')} — added ${resp.added} rule${resp.added !== 1 ? 's' : ''}, visible in Config → Excluded Files`,
        resp.refused ? 'warning' : 'success')
      const hit = p => { const lp = p.toLowerCase(); return (sugg.match || []).some(m => lp.includes(m)) }
      dismiss((report?.items || []).filter(i => hit(i.rep_path)))
      setReport(r => ({
        ...r,
        items: (r?.items || []).filter(i => !hit(i.rep_path)),
        suggestions: (r?.suggestions || []).filter(s => s.id !== sugg.id),
      }))
    } catch (e) {
      toast(e.message, 'error')
    }
    setBusy(null)
  }

  return (
    <WorkflowPage>
      <WorkflowHeader
        title="Triage"
        accent="var(--red)"
        blurb="Torrents your client holds that need a decision. Removing one never deletes a file another torrent still uses."
        /* No Refresh button: the page re-reads itself when an audit lands
           (`useAuditComplete`), which is the only event that can change what it
           shows. A button here would have been a stale page with a button. */
      />

      <WorkflowError message={error} />

      {!loading && (
        <WorkflowCrossLink
          text="Everything here has an active torrent. Files with no torrent attached:"
          linkLabel="Cleanup"
          count={cleanupCount}
          onClick={() => onNavigate && onNavigate({ tab: 'cleanup' })}
        />
      )}

      {loading && <LoadingRow label="Reading the last audit and matching against your Sonarr/Radarr libraries…" />}

      {!loading && verify && (verify.running || verify.failed) && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: 10, padding: '9px 14px', flexWrap: 'wrap',
          background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--r)',
        }}>
          {verify.running ? (
            <>
              <Spinner />
              <span style={{ fontSize: 'var(--font-base)', color: 'var(--text)' }}>Verifying live tracker status…</span>
              <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }}>
                {verify.done}/{verify.total} checked{verify.removed > 0 ? ` · ${verify.removed} recovered` : ''}
              </span>
              <span style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', marginLeft: 'auto' }}>
                Showing audit-time data meanwhile — rows may move or drop as trackers answer
              </span>
            </>
          ) : (
            <>
              <span style={{ fontSize: 'var(--font-base)', color: 'var(--yellow)' }}>
                Live tracker verification failed ({verify.failed}) — showing audit-time tracker data
                {verify.done > 0 ? ` (${verify.done}/${verify.total} verified before the error)` : ''}.
              </span>
              <Button size="sm" onClick={() => runVerify(items.filter(i => i.hash && !i.verified))}>
                ↻ Retry
              </Button>
            </>
          )}
        </div>
      )}

      {!loading && (
        <QueueSection queue={queue} items={items} clientName={client?.name || 'your client'}
          onRetry={loadQueue} onShowRow={showRow} />
      )}

      {!loading && !error && items.length === 0 && (
        <EmptyState
          title="Nothing to triage"
          sub="Every seeding torrent is imported and registered on its tracker. All clear."
        />
      )}

      {!loading && items.length > 0 && (
        <>
          {report?.truncated && (
            <div style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', fontFamily: 'var(--sans)' }}>
              {report.total != null
                ? `Showing the ${report.shown} largest of ${report.total} torrents — resolve some to see the rest.`
                : 'Showing the largest torrents — resolve some to see the rest.'}
            </div>
          )}
          {!report?.arr_configured && (
            <WorkflowWarning>
              No Sonarr/Radarr connection configured — library matching is disabled, so most items fall into “Not in Library”.
            </WorkflowWarning>
          )}

          <ArrErrorsWarning
            errors={report?.arr_errors}
            extra={'Library matching is incomplete, so “Could Not Check” replaces “Not in Library” for anything that matched nothing, '
                 + 'and some rows below may read “Import Pending” for files that are in fact imported.'}
          />

          <SeasonSwitches seasons={switches} clientName={client?.name || 'your client'}
            onReplace={item => openReplace([item])} onFind={target => openFind([target])} />

          {report?.suggestions?.length > 0 && (
            <div style={{ padding: '12px 14px', background: 'var(--surface)', border: '1px dashed var(--border2)', borderRadius: 'var(--r)', display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div style={{ fontSize: 'var(--font-base)', color: 'var(--text)' }}>
                <span style={{ fontWeight: 600 }}>Tidy up Triage</span>
                <span style={{ color: 'var(--text-dim)' }}> — some torrents here hold nothing Sonarr/Radarr will import. Exclude them in one click. The rule applies everywhere, Cleanup included (saved to Config → Excluded Files, editable there):</span>
              </div>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                {report.suggestions.map(s => (
                  <Button
                    key={s.id} size="sm"
                    onClick={() => handleSuggestionExclude(s)}
                    disabled={busy != null}
                    title={`${s.detail} — adds ${s.patterns.join(', ')}`}
                  >
                    <span>Exclude <span style={{ fontFamily: 'var(--mono)', color: 'var(--accent)' }}>{s.label}</span></span>
                    <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', fontWeight: 400 }}>
                      {s.count} · {formatBytes(s.size)}
                    </span>
                  </Button>
                ))}
              </div>
            </div>
          )}

          <div ref={filterBarRef} style={{ scrollMarginTop: 16 }} />
          <ListFilterBar fields={FILTER_FIELDS} state={filters} onChange={setFilters}
            items={items} shown={visible.length} unknownHidden={unknownHidden} noun="torrent"
            unknownNote={verify?.running
              ? 'seed time, age and ratio come from live verification, still running'
              : 'seed time, age and ratio come from live verification, which these rows did not get'}
            unloaded={unloaded} />

          {visible.length === 0 && (
            <EmptyState
              title="No torrents match these filters"
              sub={unloaded > 0
                ? `None of the ${items.length.toLocaleString()} largest torrents pass the filters above, and ${unloaded.toLocaleString()} smaller ones aren’t loaded, so no filter can reach them. Resolve some to load the rest.`
                : `${items.length.toLocaleString()} torrent${items.length !== 1 ? 's' : ''} need${items.length === 1 ? 's' : ''} triage, but none pass the filters above. Clear them to see everything.`}
            />
          )}

          {VERDICTS.map(v => {
            const sectionItems = byVerdict[v.key] || []
            if (sectionItems.length === 0) return null
            const sectionSize = sectionItems.reduce((s, i) => s + i.total_size, 0)
            const keys = sectionItems.map(itemKey)
            const allChecked  = keys.every(k => selected.has(k))
            const someChecked = !allChecked && keys.some(k => selected.has(k))

            const renderRows = (rowItems) => (
              <div style={{ background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 'var(--rl)', boxShadow: 'var(--elev-1)', overflow: 'hidden' }}>
                {rowItems.map(item => (
                  <TriageRow
                    key={itemKey(item)}
                    item={item}
                    color={v.color}
                    checked={selected.has(itemKey(item))}
                    onToggle={() => toggle(itemKey(item))}
                    client={client}
                    onNavigate={onNavigate}
                    pending={!!verify?.running && !!item.hash && !item.verified}
                    rescanned={rescanned.has(itemKey(item))}
                    unconfirmed={unconfirmed[itemKey(item)]}
                  />
                ))}
              </div>
            )

            return (
              <div key={v.key} style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <SectionHeading
                  check={{ checked: allChecked, indeterminate: someChecked, onChange: () => toggleSection(sectionItems) }}
                  dot={v.color} title={v.label}
                  meta={`${sectionItems.length} · ${formatBytes(sectionSize)}`}
                  desc={v.desc}
                />
                {v.key !== 'superseded' ? renderRows(sectionItems) : (
                  QUALITY_BUCKETS.map(b => {
                    const bucketItems = sectionItems.filter(i => qualityBucket(i) === b.key)
                    if (bucketItems.length === 0) return null
                    const bKeys = bucketItems.map(itemKey)
                    const bAll  = bKeys.every(k => selected.has(k))
                    const bSome = !bAll && bKeys.some(k => selected.has(k))
                    const bSize = bucketItems.reduce((s, i) => s + i.total_size, 0)
                    // Indented to the verdict's title, so a bucket's checkbox sits
                    // under the heading it belongs to.
                    return (
                      <div key={b.key} style={{ marginLeft: 42, marginBottom: 6, display: 'flex', flexDirection: 'column', gap: 6 }}>
                        <SectionHeading sub
                          check={{ checked: bAll, indeterminate: bSome, onChange: () => toggleSection(bucketItems) }}
                          color={b.color} title={b.label}
                          meta={`${bucketItems.length} · ${formatBytes(bSize)}`}
                          desc={b.desc}
                        />
                        {renderRows(bucketItems)}
                      </div>
                    )
                  })
                )}
              </div>
            )
          })}

          {selectedItems.length > 0 && (
            <ActionBar summary={`${selectedItems.length} torrent${selectedItems.length !== 1 ? 's' : ''} selected · ${selectedFiles} file${selectedFiles !== 1 ? 's' : ''} · ${formatBytes(selectedSize)}`}>
              {retryItems.length > 0 && (
                <Button onClick={handleRescan} disabled={busy != null}
                  title="Ask Sonarr/Radarr to scan these and import them. They decide, and they take only a new file or an upgrade, so anything refused comes back with their reason.">
                  {busy === 'rescan' ? 'Asking…' : `Retry import (${retryItems.length})`}
                </Button>
              )}
              {forceImportItems.length > 0 && (
                <Button onClick={handleForceImport} disabled={busy != null}
                  title={`Replace the library file with this release, which is the same quality, via Sonarr/Radarr's "Import Anyway". They refuse a same-quality swap on their own, because it isn't an upgrade.`}>
                  {busy === 'force' ? 'Importing…' : `Force import · same quality (${forceImportItems.length})`}
                </Button>
              )}
              {/* T26 — the label names the file it goes over: the clarifier that
                  this is a downgrade the arr refused, not an import it missed. */}
              {forceOverItems.length > 0 && (
                <Button onClick={startForceOver} disabled={busy != null}
                  title="Import this release over the better file Sonarr/Radarr holds, as a hardlink, so a torrent you seed supplies your library. They refuse it on their own because it isn't an upgrade. One dialog per row says whether your current file stays on disk before anything happens.">
                  {forceOverItems.length === 1
                    ? `Force import over ${forceOverItems[0].library.quality_name || 'library file'}…`
                    : `Force import over library (${forceOverItems.length})…`}
                </Button>
              )}
              {replaceSeasons.length > 0 && (
                <Button onClick={() => openReplace(replaceSeasons)} disabled={busy != null}
                  title="Import a pack over the files Sonarr holds for its season, as hardlinks, so one torrent seeds the season. One dialog per season shows each episode before anything happens.">
                  {replaceSeasons.length === 1
                    ? `Replace S${String(replaceSeasons[0].parsed?.season).padStart(2, '0')} with this pack…`
                    : `Replace seasons with packs (${replaceSeasons.length})…`}
                </Button>
              )}
              {findSeasons.length > 0 && (
                <Button onClick={() => openFind(findSeasons)} disabled={busy != null}
                  title="The tracker dropped these episodes, which at the end of a season usually means it posted a pack. Look for it in your client, else search Sonarr, then replace the season with it. One dialog per season.">
                  {findSeasons.length === 1 ? 'Find season pack…' : `Find season packs (${findSeasons.length})…`}
                </Button>
              )}
              {excludableItems.length > 0 && (
                <Button onClick={() => setConfirmExclude(true)} disabled={busy != null} title="Add exclusion rules so auditorr stops flagging these">
                  {busy === 'exclude' ? 'Excluding…' : 'Exclude'}
                </Button>
              )}
              {client && (clientDeleteAllowed ? (
                <Button variant="danger" onClick={openConfirm} disabled={busy != null || deletableItems.length === 0}
                  title={deletableItems.length === 0
                    ? 'None of the selected items have a torrent hash'
                    : `Remove the selected torrents via ${client.name} — files deleted only where no live seed shares them`}>
                  Remove from {client.name}
                </Button>
              ) : (
                // Deletion is off: show the action greyed out (so users know it
                // exists) with a one-click path to enable it, mirroring Trumped.
                <>
                  <span style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', alignSelf: 'center' }}>
                    Deleting via {client.name} is off —{' '}
                    <a onClick={() => onNavigate && onNavigate({ tab: 'config' })}
                      style={{ color: 'var(--yellow)', cursor: 'pointer', textDecoration: 'underline' }}>enable in Config</a>
                  </span>
                  <Button variant="danger" disabled
                    title={`Client deletion is disabled — enable “Workflow torrent deletion” in Config → Torrent Source to remove torrents via ${client.name}`}>
                    Remove from {client.name}
                  </Button>
                </>
              ))}
            </ActionBar>
          )}

          {confirmExclude && excludePatterns.length > 0 && (
            <ConfirmExcludeModal
              patterns={excludePatterns}
              subtitle={`Built from ${excludableItems.length} selected torrent${excludableItems.length !== 1 ? 's' : ''}.`}
              note={excludeSkippedNote}
              busy={busy === 'exclude'}
              onCancel={() => setConfirmExclude(false)}
              onConfirm={handleExclude}
            />
          )}

          {replaceQueue.length > 0 && (() => {
            const replaceFor = replaceQueue[0]
            // The pick leads; without one, the row the dialog was opened from.
            const siblings = items.filter(i => canReplace(i) && i.season_key === replaceFor.season_key)
            const rows = (siblings.some(s => s.reg === replaceFor.reg) ? siblings : [replaceFor, ...siblings])
              .sort((a, b) => (b.reg === replaceFor.season_pick) - (a.reg === replaceFor.season_pick))
            const pick = rows.find(s => s.reg === replaceFor.season_pick)
            return (
              <ReplaceModal
                key={replaceFor.season_key}
                step={replaceTotal > 1 ? `${replaceTotal - replaceQueue.length + 1} of ${replaceTotal}` : null}
                onSkip={replaceQueue.length > 1 ? () => leaveReplaceQueue(replaceFor.season_key) : null}
                title={replaceFor.parsed?.title}
                season={replaceFor.parsed?.season}
                packs={rows.map(s => ({
                  reg: s.reg, params: replaceParams(s), name: packName(s), group: s.release_group,
                  quality: s.parsed?.quality_label, recommended: s.reg === replaceFor.season_pick,
                }))}
                initial={(pick || replaceFor).reg}
                pickNote={pick ? `${packName(pick)} is recommended: ${PICK_REASON[pick.season_pick_reason] || 'it fits the season best'}.` : null}
                clientName={client?.name || 'your client'}
                onCancel={() => setReplaceQueue([])}
                onDone={(resp, pack) => handleReplaced(resp, rows.find(s => s.reg === pack.reg) || replaceFor)}
              />
            )
          })()}

          {packQueue.length > 0 && (
            <SeasonPackModal
              key={packQueue[0].key}
              target={packQueue[0]}
              step={packTotal > 1 ? `${packTotal - packQueue.length + 1} of ${packTotal}` : null}
              onNext={packQueue.length > 1 ? () => leavePackQueue(packQueue[0].key) : null}
              onCancel={() => setPackQueue([])}
              workflow="triage"
            />
          )}

          {forceQueue.length > 0 && (() => {
            const item = forceQueue[0]
            return (
              <ForceImportModal
                key={itemKey(item)}
                title={item.library?.service === 'radarr'
                  ? `${item.library.title || item.parsed?.title}${item.library.year ? ` (${item.library.year})` : ''}`
                  : `${item.library?.title || item.parsed?.title}${episodeTag(item)}`}
                params={forceParams(item)}
                clientName={client?.name || 'your client'}
                step={forceTotal > 1 ? `${forceTotal - forceQueue.length + 1} of ${forceTotal}` : null}
                onSkip={forceQueue.length > 1 ? () => leaveForceQueue(item) : null}
                onCancel={() => setForceQueue([])}
                onDone={resp => handleForced(resp, item)}
              />
            )
          })()}

          {confirmOpen && (
            <ConfirmDeleteModal
              items={deletableItems}
              groups={groups}
              plan={removalPlan}
              meta={groupsMeta}
              scopes={scopes}
              resolving={resolving}
              resolveError={resolveError}
              ambiguity={ambiguity}
              onSetItemScope={setItemScope}
              onSetAllScopes={setAllScopes}
              skippedCount={selectedItems.length - deletableItems.length}
              clientName={client?.name || 'client'}
              busy={busy === 'delete'}
              onCancel={() => setConfirmOpen(false)}
              onConfirm={handleClientDelete}
            />
          )}
        </>
      )}
      <SpinKeyframes />
      <style>{`@keyframes triagePulse { 0%, 100% { opacity: .25 } 50% { opacity: .75 } }`}</style>
    </WorkflowPage>
  )
}

// A small two-way scope switch: delete just the recorded torrent, or the whole
// hardlinked cross-seed group. The destructive choice keeps its red label when
// selected — colour as text, the one place hue earns a filter segment.
function ScopeSwitch({ scope, groupSize, onChange }) {
  return (
    <Segmented value={scope} onChange={onChange} label="Removal scope" options={[
      { value: 'one', label: 'This torrent only' },
      { value: 'all', label: `All ${groupSize} cross-seeds`, tone: 'var(--red)' },
    ]} />
  )
}

// ── T22: Replace with this pack ──────────────────────────────────────────────
// The dialog lives in SeasonPack.jsx, which Triage, the season-pack dialog and
// the Import Jobs panel all open it from. What Triage hands it is its rows.

const PICK_REASON = {
  quality:  'the better release, and the one Sonarr would keep',
  library:  'it already supplies more of your library',
  episodes: 'it holds more of the season',
}

function replaceParams(pack) {
  return {
    hash: pack.hash, instance_id: pack.instance_id,
    connection_id: pack.library?.connection_id, arr_id: pack.library?.arr_id, season: pack.parsed?.season,
  }
}


function ConfirmDeleteModal({
  items, groups, plan, meta, scopes, resolving, resolveError, ambiguity,
  onSetItemScope, onSetAllScopes, skippedCount, clientName, busy, onCancel, onConfirm,
}) {
  const settled   = !resolving && !resolveError
  const missing   = settled ? items.filter(i => (groups[regKey(i)] || []).length === 0) : []
  const totalSize = items.filter(i => !missing.includes(i))
                         .reduce((s, i) => s + (i.torrent_size ?? i.total_size), 0)
  const anyGroups = items.some(i => (groups[regKey(i)] || []).length > 1)
  const unchecked = settled && meta && !meta.checked

  const torrentCount = plan.items.length
  const deleting = Object.values(plan.files).filter(d => d.files === 'delete').length
  // Remove's label states the file outcome, so the button is never the first
  // place a user learns which files go.
  const confirmLabel = busy ? 'Removing…'
    : `Remove ${torrentCount} torrent${torrentCount !== 1 ? 's' : ''}${
        deleting === 0 ? ' · keep files'
          : deleting === torrentCount ? ' and their files'
          : ` · delete files of ${deleting}`}`

  useEffect(() => {
    const onKey = e => { if (e.key === 'Escape') onCancel() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onCancel])

  // One torrent's file decision, with the reason on hover.
  const decisionTag = h => {
    const d = plan.files[h]
    if (!d) return null
    const kept = d.files === 'keep'
    const unsure = d.reason === 'unknown' || d.reason === 'unusable_listing'
    return (
      <span title={`${kept ? 'Files kept' : 'Files deleted'} — ${FILE_REASON[d.reason] || d.reason}`}
            style={{ flexShrink: 0, fontFamily: 'var(--sans)', color: kept ? (unsure ? 'var(--yellow)' : 'var(--text-dim)') : 'var(--red)' }}>
        {kept ? (unsure ? 'files kept — not checked' : 'files kept') : 'files deleted'}
      </span>
    )
  }

  // Portal to <body>: the page container's fade-in animation leaves a
  // persistent transform, which makes position:fixed resolve against the
  // (very tall) page instead of the viewport — the dialog would center
  // thousands of pixels off-screen, leaving only the dimmed backdrop.
  return createPortal(
    <div
      onClick={onCancel}
      style={{
        position: 'fixed', inset: 0, zIndex: 200, display: 'flex',
        alignItems: 'center', justifyContent: 'center',
        background: 'rgba(0,0,0,0.55)',
      }}
    >
      <div
        onClick={e => e.stopPropagation()}
        style={{
          width: 'min(560px, calc(100vw - 48px))', maxHeight: 'calc(100vh - 96px)',
          display: 'flex', flexDirection: 'column',
          background: 'var(--surface)', border: '1px solid var(--border2)',
          borderRadius: 12, boxShadow: '0 16px 60px rgba(0,0,0,0.5)',
        }}
      >
        <div style={{ padding: '18px 20px 0' }}>
          <div style={{ fontSize: 'var(--font-lg)', fontWeight: 700, color: 'var(--red)' }}>Remove from {clientName}</div>
          <p style={{ fontSize: 'var(--font-base)', color: 'var(--text)', lineHeight: 1.6, margin: '10px 0 0' }}>
            Removes <b>{torrentCount} torrent{torrentCount !== 1 ? 's' : ''}</b> (<b>{formatBytes(totalSize)}</b>) from {clientName}.
            A torrent’s files are deleted <b>only</b> where auditorr established that nothing staying in {clientName} uses
            them; files a remaining torrent shares, and files it could not check, are kept. Each torrent below says which. There is no undo.
          </p>
          {skippedCount > 0 && (
            <p style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', margin: '8px 0 0' }}>
              {skippedCount} selected item{skippedCount !== 1 ? 's have' : ' has'} no torrent hash and will be skipped.
            </p>
          )}
          {/* A failed resolve never reads as "no cross-seeds": it is "could not
              check", and removing then keeps every file (S01, decision a). */}
          {ambiguity && (
            <div style={{ margin: '8px 0 0' }}><RegistrationWarning refusal={ambiguity} /></div>
          )}
          {resolveError && !ambiguity && (
            <p style={{ fontSize: 'var(--font-base)', color: 'var(--yellow)', margin: '8px 0 0', lineHeight: 1.5 }}>
              Couldn’t check for cross-seeds ({resolveError}), so auditorr can’t tell what else uses these files.
              Removing keeps every file: the torrents leave {clientName} and their files stay on disk, where Cleanup can check them later.
            </p>
          )}
          {unchecked && (
            <p style={{ fontSize: 'var(--font-base)', color: 'var(--yellow)', margin: '8px 0 0', lineHeight: 1.5 }}>
              {meta.unknown_listings > 0
                ? `${meta.unknown_listings} torrent${meta.unknown_listings !== 1 ? 's' : ''} in ${clientName} did not return a file list${meta.bounded ? ', and the search stopped at its limit' : ''}`
                : `${clientName} holds more near matches than auditorr checks at once`}
              , so any of them could be using these files. Files are kept for every torrent here.
            </p>
          )}
          {missing.length > 0 && (
            <p style={{ fontSize: 'var(--font-base)', color: 'var(--text-dim)', margin: '8px 0 0' }}>
              {missing.length} selected torrent{missing.length !== 1 ? 's are' : ' is'} no longer in {clientName} — nothing to remove.
            </p>
          )}
          {anyGroups && !resolving && (
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, margin: '12px 0 0', fontSize: 'var(--font-base)', color: 'var(--text-dim)' }}>
              <span>Choose how much of each cross-seed group to remove. Apply to all:</span>
              <Button size="sm" onClick={() => onSetAllScopes('one')}>This torrent only</Button>
              <Button size="sm" onClick={() => onSetAllScopes('all')}>All cross-seeds</Button>
            </div>
          )}
        </div>
        <div style={{ margin: '14px 20px 0', border: '1px solid var(--border)', borderRadius: 8, overflowY: 'auto', flex: '0 1 auto' }}>
          {resolving && (
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '12px 14px', fontSize: 'var(--font-base)', fontFamily: 'var(--sans)', color: 'var(--text-dim)' }}>
              <Spinner /> Finding cross-seeds in {clientName}…
            </div>
          )}
          {items.map(item => {
            const grp   = groups[regKey(item)] || []
            // Two instances holding one torrent are two members with one name;
            // the instance is what tells them apart (S05).
            const multiInstance = new Set(grp.map(m => m.instance_id)).size > 1
            const scope = scopes[itemKey(item)] || 'one'
            const hasGroup = grp.length > 1
            const gone = settled && grp.length === 0
            const paths = (item.paths || []).map(p => p.replace(/\\/g, '/'))
            const shownPaths = paths.slice(0, 6)
            return (
              <div key={itemKey(item)} style={{ padding: '8px 12px', borderBottom: '1px solid var(--border)', opacity: gone ? 0.6 : 1 }}>
                <div style={{ display: 'flex', alignItems: 'baseline', gap: 10 }}>
                  <span style={{ ...ITEM_TITLE, flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {item.parsed?.title || (item.rep_path || '').replace(/\\/g, '/').split('/').pop()}
                    {item.parsed?.year ? ` (${item.parsed.year})` : ''}
                  </span>
                  {item.seeding_time != null && (
                    <span title="Total time seeding" style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', flexShrink: 0 }}>
                      seeded {formatDuration(item.seeding_time)}
                    </span>
                  )}
                  <span style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text)', flexShrink: 0 }}>
                    {formatBytes(item.torrent_size ?? item.total_size)}
                  </span>
                </div>

                {hasGroup ? (
                  <>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 6 }}>
                      <ScopeSwitch scope={scope} groupSize={grp.length} onChange={s => onSetItemScope(itemKey(item), s)} />
                    </div>
                    <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 3 }}>
                      {grp.map(m => {
                        // Straight off the plan the page will post: a member another
                        // selected row removes is removed here too.
                        const willRemove = plan.removal.has(regKey(m))
                        return (
                          <div key={regKey(m)} title={m.name} style={{ display: 'flex', alignItems: 'baseline', gap: 8, fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)' }}>
                            <span style={{
                              flexShrink: 0, width: 48, fontFamily: 'var(--sans)', color: willRemove ? 'var(--red)' : 'var(--text-dim)',
                              fontWeight: willRemove ? 700 : 400,
                            }}>
                              {willRemove ? 'remove' : 'keep'}
                            </span>
                            <span style={{ flex: 1, minWidth: 0, color: willRemove ? 'var(--text)' : 'var(--text-dim)', opacity: willRemove ? 1 : 0.7, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                              {m.name}
                            </span>
                            {willRemove && decisionTag(regKey(m))}
                            {multiInstance && m.instance_name && <span style={{ flexShrink: 0, color: 'var(--text-dim)' }}>{m.instance_name}</span>}
                            {m.tracker && <span style={{ flexShrink: 0, color: 'var(--text-dim)' }}>{m.tracker}</span>}
                            {m.seeding_time != null && <span style={{ flexShrink: 0, color: 'var(--text-dim)' }}>{formatDuration(m.seeding_time)}</span>}
                          </div>
                        )
                      })}
                    </div>
                  </>
                ) : (
                  <>
                    <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, marginTop: 3, fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)' }}>
                      <span title={item.hash} style={{ flexShrink: 0 }}>hash {String(item.hash).slice(0, 12)}…</span>
                      {(item.trackers || [])[0] && <span style={{ flexShrink: 0 }}>{item.trackers[0]}</span>}
                      {!resolving && (
                        <span style={{ flexShrink: 0, fontFamily: 'var(--sans)' }}>
                          {gone ? `no longer in ${clientName}`
                            : resolveError ? 'cross-seeds not checked'
                            : unchecked ? 'no cross-seeds found'
                            : 'no cross-seeds'}
                        </span>
                      )}
                      {!resolving && plan.removal.has(regKey(item)) && decisionTag(regKey(item))}
                    </div>
                    <div style={{ marginTop: 4 }}>
                      {shownPaths.map(p => (
                        <div key={p} title={p} style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', opacity: 0.75, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {p}
                        </div>
                      ))}
                      {paths.length > shownPaths.length && (
                        <div style={{ fontSize: 'var(--font-sm)', fontFamily: 'var(--mono)', color: 'var(--text-dim)', opacity: 0.6 }}>
                          +{paths.length - shownPaths.length} more files
                        </div>
                      )}
                    </div>
                  </>
                )}
              </div>
            )
          })}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '14px 20px 18px' }}>
          {busy && (
            <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 'var(--font-base)', fontFamily: 'var(--sans)', color: 'var(--text-dim)' }}>
              <Spinner /> Removing via {clientName}…
            </span>
          )}
          <span style={{ flex: 1 }} />
          <Button onClick={onCancel}>{busy ? 'Continue in background' : 'Cancel'}</Button>
          <Button variant="danger" onClick={onConfirm} disabled={busy || resolving || torrentCount === 0}>
            {confirmLabel}
          </Button>
        </div>
      </div>
    </div>,
    document.body
  )
}
