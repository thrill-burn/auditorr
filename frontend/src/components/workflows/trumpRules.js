// Trumped's page rules (TR31), React-free so backend_tests/test_trump_rules.py
// can run them under node. One click runs every search, so these decide the two
// things a click per step used to: when a torrent is certain enough to go on
// without asking, and what the last button may do.

// Per trumped release:
//   exact    the suggested torrent has the PM's own name: go on with it
//   missing  the client holds nothing for it but the replacement itself
//   choose   anything else. `auto` is only the closest release of the title,
//            and with the trumped one gone from the client that is a different
//            encode, so it is suggested and never acted on.
export function pickState(pick, held = []) {
  const heldRegs = new Set(held.map(h => h.reg))
  const cands = pick.candidates || []
  if (cands.every(c => heldRegs.has(c.reg))) return 'missing'
  const auto = cands.find(c => c.reg === pick.auto)
  return auto && auto.exact && !auto.replacement ? 'exact' : 'choose'
}

// The picker's starting selection. `undefined` is "not decided", `null` is the
// user's "None of these"; a missing release has nothing to decide.
export function startSelection(picks, held = []) {
  return picks.map(p => (pickState(p, held) === 'missing' ? null : p.auto ?? undefined))
}

export const needsChoice = (picks, held = []) => picks.some(p => pickState(p, held) === 'choose')
export const allDecided = selected => selected.every(s => s !== undefined)
export const seedsOf = selected => [...new Set(selected.filter(Boolean))]

// What the last button does.
//   choice   the release to grab; `null` for "don't grab"; `undefined` while
//            undecided, when nothing is offered: a removal with no replacement
//            has to be chosen, never fallen into.
// `remove` needs a group, the permission, and the replacement not sharing the
// group's files (removing those with their files would delete it).
export function swapAction({ torrents = [], partial = false, ackPartial = false, canDelete = false, choice }) {
  const grab = !!choice
  const sharesFiles = torrents.some(t => t.replacement)
  const remove = torrents.length > 0 && canDelete && !sharesFiles
  const wait = choice === undefined ? 'release'
    : !grab && !remove ? 'nothing'
      : remove && partial && !ackPartial ? 'partial' : null
  return { grab, remove, sharesFiles, wait }
}

// Exact-named torrents left out of the group: a cross-seed with hardlinks of
// its own keeps its files and stays. The picker used to be where one was seen.
export function sameNameOutside(picks, torrents) {
  const inGroup = new Set(torrents.map(t => t.reg))
  const out = new Map()
  for (const p of picks) for (const c of p.candidates || []) {
    if (c.exact && !c.replacement && !inGroup.has(c.reg)) out.set(c.reg, c)
  }
  return [...out.values()]
}

// The PM's tracker has no torrent in the group. Only sayable when every member
// names a tracker: qBittorrent leaves the field empty once none is working,
// which is exactly what a trumped torrent looks like.
export function pmTrackerAbsent(torrents, indexer) {
  return !!indexer && torrents.length > 0 && torrents.every(t => t.tracker && !t.pm_tracker)
}
