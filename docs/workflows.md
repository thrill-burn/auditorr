# Workflows

The dashboard tells you what's wrong. Workflows fix it.

Four of them correspond directly to the four dashboard cards, in the same order
and the same colors. The fifth, Trumped, has no card — it starts from a tracker
PM rather than from an audit finding. The sixth, Prune, has none either: it
starts from a disk that's filling up, and reads your watch history from Plex.

| Workflow | Targets | Ends with |
| --- | --- | --- |
| [Backfill](#backfill) | Media with no torrent behind it | A grab in Sonarr/Radarr |
| [Cleanup](#cleanup) | Torrent files with no torrent | A delete script you review |
| [Triage](#triage) | Torrents that are in some kind of trouble | An import, an exclusion, or a client delete |
| [Dedupe](#dedupe) | The same bytes stored twice | A script that replaces copies with hardlinks |
| [Trumped](#trumped) | A trumped release and its cross-seeds | The old group gone, the replacement grabbed |
| [Prune](#prune) | Titles that take space and aren't watched or earning | A confirmed delete, through Sonarr/Radarr and your client |

Nothing here acts on its own. Every workflow ends with either a script you read
before running, or a confirmed action on selections you made.

---

## Rounds

**Rounds** is the index for the six. It's the page to open when you know
something needs doing but not which thing.

Each workflow gets one row, in a state auditorr works out from your last audit:

| State | Means |
| --- | --- |
| **Needs you** | Over the threshold you configured for that component. |
| **Blocked** | Can't run until you finish something in Config. |
| **Could improve** | Under the threshold, but there's still something there. |
| **Clear** | Nothing to do. The row stays, so you know it's being watched. |
| **On standby** | Trumped and Prune. Trumped starts when a tracker PMs you, Prune when you need the space. Prune reads **Blocked** until Plex is set up. |

The rows sit in three fixed sections, and the sections are the point:

- **Baseline** — Cleanup and Dedupe. Clear these once at the start, then keep an
  eye on them. They collapse to a single line once they're clear.
- **Ongoing** — Triage, then Backfill. These never have a last item. New
  downloads keep refilling Triage, and a library that keeps growing keeps
  finding new gaps for Backfill.
- **On demand** — Trumped and Prune. Nothing to do until a tracker asks, or
  until you need the space.

The order never changes between visits, and it isn't ranked by whichever number
is biggest today. Hardlinked Media is 70 of the 100 health points because it's
the *hardest* thing to fix, not the first — sorting by score would hand a new
install the slowest workflow in the app as step one.

<p><img src="rounds.png" alt="Rounds" width="100%" /></p>

### Useless prizes

Under the work is a shelf of prizes, and the heading is not being modest: over
650 rungs across 43 ladders, plus three dozen one-off feats, for things like how
much you have, how much you've given back, and how long auditorr has been
running. Every rung is named rather than numbered — the joke only works if it's
specific — and each medallion shows which rung you're on out of how many, and
says what its number counts, because a name like *Geological Layer* means nothing
on its own. Open one and you get the full ladder: every rung named, with the
threshold that unlocks it and the day you reached it.

The prizes open on two short lists: **Closest to unlocking**, the rungs you're
nearest, and **Recently earned**, the last five, with anything new since your
last visit marked *new*. A line under the page title says how much that was.
**Pin** up to five ladders or feats (from a ladder's panel, a feat's card or the
list itself) and they lead *Closest to unlocking*; pin three and the list is only
what you pinned. Your browser remembers your pins and your last visit.

Feats are the one-offs. A locked one that counts something shows how far along
you are (*7 / 15*), an earned one says the day you earned it, and a few are
hidden until you earn them. A feat that's a ladder's rung said again, such as
*A Quiet Week* beside Steady Hand's seven-day rung, is that rung's **milestone**:
it's shown on the rung in the ladder's panel instead of as a card of its own, so
the same thing isn't on the page twice. It still pays its points.

The shelf tries hard not to go dead once your library is in good shape, which is
the point at which a prize layer usually gives up on you. Several ladders exist
specifically for that: **Conservator** is the largest library you've ever held
with nothing at all wrong with it, **Atlas** multiplies everything you seed by
how long you've seeded it (the one number that can't be bought — 20 TB held for
five years beats 500 TB held for three weeks), **Old Faithful** is your
longest-lived single torrent, and **Fire Brigade** counts messes you cleared
within a day of them appearing, because a library that stays clean never gets
another chance to kill one.

Each workflow row also carries one prize of its own, shown beside the work, and
**none of them is measured in bytes** — a prize that grows when you buy a drive
isn't a prize for anything. Cleanup and Dedupe each get a pair: how long you've
held the clean state (**Sentinel**, **Singleton**) and how many times you've had
to take it back (**Exterminator**, **Clone Hunter**). Triage counts items
shovelled off the pile (**Shoveler**) and Backfill counts files you found a
torrent for (**Matchmaker**), because those two never finish. Trumped tallies
swaps you complied with (**Kingmaker**), and Prune counts titles you deleted
(**Topiarist**), one per title, never by size. Prune counts the deletes you made
before it was on Rounds, too: the first scan after you update reads them from
Prune's own record of deletes.

They're monotonic: prizes are awarded for what you've done and are never taken
back if your library shrinks or a count climbs again. Nothing about them appears
anywhere else in the app.

### The record

Under the shelf is **The record**: every rung and every feat, newest first, with the
day it landed, what it was worth, and a running points total down the right that
ends on the same figure as the rank at the top of the page. The shelf is what
you have; this is what you did, and when. It shows the last few and expands to
everything. A rung and its milestone that landed together are one row.

<p><img src="rounds-history.png" alt="The achievement record at the foot of Rounds" width="100%" /></p>

Each row also says what it took, in full: `25.0 TB in the media library`, `30
days without an orphan`, `500 audits by the watchdog`, `72.0 h spent scanning`.
A name like *Geological Layer* is a punchline with no setup, and *rung 12 of 21*
only says where it sits on its ladder. A feat has no threshold, so it shows the
condition it was awarded on instead.

If you upgraded into this, the record isn't empty. On the first audit afterwards
auditorr replays your audit log and dates everything that log can prove — audits
completed, your best score, days observed, streaks at 90 and 100, scans by the
watchdog, the scheduler and by hand, hours spent scanning, peak RAM. On a
long-running install that is usually over a hundred entries going back to your
first scan.

The rest genuinely can't be dated afterwards. auditorr keeps no day-by-day
record of library size or file counts, so there is no honest answer to "when did
I pass 25 TB" — those are summed into one line at the foot of the record saying
how many rungs and feats you were already holding. Everything from that point on
is dated as it happens.

---

## Backfill

**Targets orphaned media**: files in your library with no hardlink to any
seeding torrent — a trumped release, a dead tracker, a rip you made yourself.
They cost you disk space and return nothing.

Backfill matches those files against your Sonarr/Radarr library, then searches
your indexers for a version that is actually seeding. Only torrent releases are
offered, because a Usenet download can't seed. Usenet indexers aren't listed in
the indexer pickers either.

<p><img src="backfill-config.png" alt="Backfill workflow" width="100%" /></p>

While a search runs and after it, the line under its heading lists the filters
it used, for example *Filters: your file's quality or better · also seeding on*
followed by the tracker you chose. Only what narrows the search is listed (a row left on *All* or *Any*
isn't), and a search with no filters has no line. It's the search's own record,
so it's right even for a search you come back to later or one started in
another tab.

**From the library map.** The Dashboard's library map draws every title not
seeded in blue. Click one, or a title on the *Biggest gaps* card below it, and
Backfill searches that title straight away: a movie is one search, a show one
per season pack or unseeded episode, up to 10. The line under the results says
what was searched, and if the title had more than 10, how many it has. Your
**Indexer Strategy** applies as it does to every search, so if *Must also be
seeding on* names a tracker, only releases also listed there are offered. It goes
by the title's folder, not its name, so a show whose folder is named differently
from its title in Sonarr is still found. A search started this way asks for
releases at your file's quality or better, of any resolution, source or HDR,
instead of the quality filters you last used, so a filter left on 2160p can't
hide the 1080p release a 1080p show needs. To change any of that, click **New
Search**: the settings open on the same title, with **Show everything** to go
back to the whole library, and what you change there is for that search only;
the filters and search depth you keep for the whole library stay as they were.
If there's nothing to search, Backfill says so at the top of the page, under
the title's name, and opens the settings: Sonarr and Radarr manage none of that
folder's unseeded files, or they're excluded. If another search is still
running, Backfill shows that one and says so, since only one runs at a time.

Yellow, red and purple tiles open Cleanup, Triage and Dedupe the same way;
Cleanup and Triage start with that release's folder in their search.

**Unmanaged files aren't blue.** A library file that isn't seeded and that
neither Sonarr nor Radarr holds is drawn in plain grey and named *Unmanaged*:
an old copy of a movie in a folder of its own beside the one Radarr has, a show
folder whose episodes Sonarr never imported, a film's extras. Backfill can only
search for what an arr manages, so clicking one opens Media on that folder
instead, where you can add it to Sonarr or Radarr or delete a spare copy.
Subtitles, posters and other files no arr lists count as unmanaged only when no
file beside them is in an arr. Each scan asks Sonarr and Radarr which files they
hold while it reads your folders; if any of them doesn't answer, nothing is
marked unmanaged on that scan, those files stay blue, and the Dashboard's *Last
scan* card says so.

**A file in two places in your library.** A hardlink takes no extra space, so
the map draws a file once, however many folders hold it. When Sonarr or Radarr
holds the file at one path and a folder no arr holds links to it too (a movie
hardlinked into a folder named for another film, say), your media server can
list it there as a title of its own. The Dashboard's *Last scan* card counts
these as *Extra links*, and *Show* opens Media on them; the file is named by
the arr's path, tagged *extra link*, and its info button lists the other paths.
Deleting an extra link frees no space. If the second folder is on purpose, such
as a hand-picked library of hardlinks, exclude it in Settings and the scan stops
counting it.

**Subtitles and artwork aren't blue either.** A subtitle Bazarr wrote, or an
`.nfo` or poster your media server keeps beside a video, isn't in any torrent,
and Backfill can't search for it. The map draws it in its title like any other
file with nothing to do, so a title whose video is linked counts as fully
linked. *New in the library* counts only videos, so it doesn't count one
either.

**New in the library** counts the videos that arrived in your library each
day, and how: hardlinked, as a copy of a torrent file (the link wasn't made,
so the file takes its space twice), or not seeded. A video you moved or
renamed within the library isn't new, so it isn't counted; the card says how
many there were. Click a day to open the Changes page on that day's new
library files, each marked with how it arrived.

### Season packs and single episodes

A Sonarr season is searched as **one season pack only when every episode file
Sonarr holds in that season is unseeded**. Otherwise each unseeded episode is
searched on its own. The rows say which: `S01 season pack · 10 ep`, or `S01E05`.

This matters more than it looks. A pack grabbed to backfill one episode of a
season whose other nine are already seeding downloads the whole season, and
importing it replaces all ten library files — so the nine torrents that were
hardlinked to them become orphans, and the health score falls on two counts at
once. An episode search can still turn up a season pack or a multi-episode
release, and those are left off an episode row. Where Sonarr hasn't numbered
every file of a show, auditorr can't show that a season is fully unseeded, so
it searches episode by episode.

When you *do* want the whole season on one pack, *Switch seasons over to a
pack*, above the results, lists each season with single-episode rows in the run,
with a **Find season pack…** button. It opens
[Find the season pack](#find-the-season-pack), which checks your client for a
pack first and shows which episodes are still seeded before anything moves.

A release offered on a row has to cover **exactly** what that row's file holds,
in the **same season**. A file holding two episodes (`S01E01E02`) is only
offered two-episode releases: Sonarr replaces the whole existing file when it
imports, so a single-episode release would delete the other episode's file. And
a release for the same episode number in another season (`S02E01`, or the
special `S00E01`) isn't offered for `S01E01`, nor another season's pack for a
season-pack row. A release Sonarr matched to this show but not to an episode is
still shown. A release Sonarr matched to another show in your library, or to no
show at all, isn't: some indexers answer a search with their latest uploads,
and grabbing one of those from this row would download the other show, or
Sonarr would refuse it. Radarr's releases follow the same rule for movies.

### Ranking

**Best available (upgrade)** (the default) keeps Sonarr/Radarr's own order —
custom format score, quality, seeders — the order your quality profile already
tunes. **Closest to my file** instead puts first the release that looks like the
file you already have: an exact size match, then one within 1% (a scene
torrent's `.nfo` and sample), then the same quality, then the same HDR, then the
most seeders. That's the release your file came from, so grabbing it gets you a
seed without changing what the library holds — pick it when a backfill shouldn't
turn into an upgrade. Either way, each release shows its size against your file
(`= exact`, `+1.2 GB`) and whether size, quality and HDR agree.

Results can also be filtered by resolution (including **480p / SD**), source
(including **DVD**) and HDR format. These filters go by the quality Sonarr/Radarr
names each release with, so they mean the same on both — Radarr reports a DVD
release with no resolution at all, and the SD option still finds it. **Minimum:
Your file** keeps only releases at each file's own quality or better (resolution
first, then source), so one setting suits a library that's part 1080p and part
2160p; for a season pack it's the lowest quality in the season. A release whose
quality can't be read is kept.

When a row comes back empty, it says why: how many releases the quality filter
hid and which qualities they were, how many were below your file, or that none
were on the indexers you chose. Hover the line for the whole count, including
the releases Sonarr/Radarr listed for other titles.

### Grabbing and importing

When a search finds several releases, the best one in the order you chose is
picked to start with. Click another to pick it instead (the title opens the
release's page on the tracker). **Grab this pack** or **Grab this release**
grabs the picked one. Each title is grabbed once: after a grab, the pick stays
on the release that was grabbed.

Grabbing hands the release to Sonarr/Radarr, which downloads and imports it
normally — the new torrent hardlinks into the library and the file stops being
orphaned. When the arr parks the download because it isn't an upgrade (usual
for a backfill, since you already have this content), auditorr imports it
anyway — but only over the episodes that row was for, and always as a copy, so
nothing is moved out from under a seeding torrent. If the arr doesn't say where
the download is, or auditorr can't tell which episodes the row covered, it stops
and asks you to finish the import in Sonarr/Radarr rather than guessing.

auditorr follows the download in the **Import Jobs** panel at the bottom right,
with how far it has got (from the arr's queue — a spinner when the arr doesn't
report a size), and says **Imported** only when the arr's file for that movie — or for those
episodes — actually changed. Everything else gets its own answer rather than a
green tick: *Download failed* (the arr says so, with its reason), *Never queued*,
*No new file* (it left the queue without one — removed or blocklisted in the
arr), *Could not check* (the queue couldn't be read), *Still downloading* (after
two hours; the arr will import it when it finishes — auditorr never forces an
import of a file still being written), and *Unconfirmed* (it imported, but the
arr's file couldn't be read to prove it). Where the indexer gives one, the
release's info hash is used to tell this download apart from another of the same
title in the queue; with two indistinguishable downloads for one item, auditorr
won't force either.

Once Sonarr/Radarr accepts a grab, that candidate leaves the page — and isn't
searched again by your next run — until the next scan. If that scan still finds
the file unseeded (say it ran before the download imported), the candidate comes
back, and grabbing it again is refused while the first download is in the queue.

A grab that fails because the release has dropped out of the arr's cache is
searched again and retried once. Any other failure is shown under the title
with Sonarr/Radarr's reason, and the button is there to try again (or pick
another release first). auditorr never retries it by itself, because a timeout
may be a grab that actually went through, and retrying it would download the
release twice. For the same reason, when the arr's queue already has a
download for those episodes or that movie, nothing is grabbed unless you click
**Grab anyway**.

### Runs

A search keeps running if you leave the page, and Backfill picks it back up when
you come back in the same browser tab. Starting a second search while one is
running shows you the running one instead of stopping it. A search nobody is
watching stops itself after ten minutes, and a finished one is kept for an hour.

### The rest of the page

**Root Folders** are the root folders configured in Sonarr/Radarr; a file under
none of them is grouped under **Other**.

**Search Depth** reports two different units in two sentences: candidates (a
season pack is one) and files. Of the unseeded files that didn't match your
library, it separates subtitles, artwork and other files no arr indexes from
**video files that didn't match**, which are the number worth acting on. If
little of your library matched, a path mapping is the usual cause. If most of
it did, those videos are files Sonarr/Radarr don't track at those paths — a
title they don't manage, or manage somewhere else. Where one of those videos has
the same file name as a file Sonarr/Radarr does hold, the page shows the two
paths together — yours and the arr's — which usually makes a path-mapping
mismatch obvious. Nothing is shown for a video no arr file shares a name with.

**Indexer strategy** lets you say "download from these indexers, but only if the
release is also on that one" — useful when you want to satisfy one tracker's
seeding requirements using another's copy. Downloading a release from one of
those indexers counts as it being listed there. Filter preferences persist
between visits.

---

## Cleanup

**Targets orphaned torrent files**: files sitting in your torrent folder that
no torrent in your client claims. Nothing is seeding them and nothing is
protecting them.

Cleanup is the one workflow whose result can't be undone — its script deletes
files — so the page is organised around one question: **does anything else
still hold this data?**

- **Your library keeps a copy** comes first. Another hardlink to the file stays
  on disk — normally your media library's copy — so deleting the torrent-folder
  path loses nothing, and frees nothing either. Clearing this pile is what tidies
  a torrent folder.
- **A torrent keeps a copy** comes next: leftover hardlinks. No torrent uses
  these paths, but a torrent in your client uses the same file at another path.
  The usual cause is a cross-seed removed with its files kept, which leaves its
  folder behind. Deleting them frees nothing, since the torrent still holds the
  data. Clearing them still helps: a tool that decides whether something was
  imported by counting hardlinks, like a qui automation, reads a leftover as a
  library copy and keeps a torrent your arr never imported. The torrent's own
  path is never listed here, so it can't be selected.
- **This is the only copy** comes after those. Deleting these is permanent.
- **Could not check** appears only when your client didn't fully answer on the
  last scan. Those files might belong to a live torrent, so they're shown but
  can't be selected until a scan reads every torrent's file list.

Every file carries its state as a coloured dot — **library copy**, **linked
elsewhere** (a hardlink outside your torrent and media folders, such as a
snapshot), **torrent copy** (a leftover hardlink), **only copy** or **could not
check** — and its age. The state is
spelled out only where a file differs from its pile's heading: a release lands
in the pile of its most alarming file, so a folder under *This is the only copy*
can still hold a library copy, and that file says so. Within each pile the oldest comes
first: a file that has sat there for years is likelier junk than one from this
week. A file hardlinked at two places in your torrent folder — a cross-seed
whose torrents are both gone — is one row listing both paths, because its space
is freed only when both are deleted. **Frees up to** is a maximum; the
script reports what it actually frees.

Files are grouped by release folder so you review whole releases rather than
individual files, and nothing is ever selected for you. A release folder
holding a single file is one line naming the folder and the file.

**Empty folders** are listed last, apart from the files: folders in your torrent
folder with nothing in them at any depth, usually left behind when a torrent's
files were deleted or moved. Removing them frees nothing, so they don't count
toward the sidebar badge or the health score. These are never listed, following
the rules of [qui's Orphan Scan](https://getqui.com/docs/features/orphan-scan/):

- your torrent folder itself;
- a folder your client saves into, or one above it: a live torrent's save
  folder, every category's folder, the default save folder and the incomplete
  downloads folder. An empty category folder is about to be filled again;
- a folder an exclusion rule covers, or one holding anything at all, a hidden
  file or a link included;
- a folder changed in the last ten minutes, which may be a download starting.

If your client's categories didn't load on the last scan, no empty folders are
offered, and the page says so rather than showing none.

**If a torrent's file list didn't load**, auditorr counts everything in that
torrent's folder as the torrent's, so nothing in it is offered for deletion by
mistake. The cost is that a stray file in that folder can't show up here until a
scan reads the list. The page says when this happened and which folders it
couldn't look inside, even when there's nothing else to clean up.

<p><img src="workflow-cleanup.png" alt="Cleanup workflow" width="100%" /></p>

A filter bar above the piles narrows the list by path, by **Modified** (how long
since the file changed) and by **Size**, and works as
[Triage's does](#filtering-the-list). A folder's totals count only the files
shown, and a folder the filter cut down says so ("2 of 5 files"). Empty folders
follow the path and Modified filters too; to a Size range they hold nothing.

### The delete script

Select what you want gone and generate a delete script — plain bash, using paths
relative to your torrent directory. **Right before building it, auditorr asks
your torrent client about the selection again.** Any file a torrent claims now —
a cross-seed tool injected one since the scan, or you re-added a torrent — is
left out, and both the dialog and the script's header say how many. If your
client, or any qui instance, doesn't answer, no script is built.

The script:

- checks that it's running in your torrent folder, by looking for folders that
  will still be there after it runs: your category folders, or the folders of
  torrents you're still seeding. In the rare case it has none to look for, it
  says so and, run from a terminal, asks before deleting;
- warns if it was generated more than a day ago (it doesn't refuse — the clock on
  the machine running it isn't auditorr's);
- counts every file as **deleted**, **already gone** or **FAILED**. A delete that
  fails — a read-only mount, a permission problem — is reported as a failure,
  never as done, and the script exits non-zero;
- removes release folders it emptied — never a category folder, and never one
  that still holds anything;
- removes the empty folders you selected, each only while it's still empty. One
  that gained a file since the scan is left alone and reported as no longer
  empty. A folder a torrent saves into by the time you build the script is left
  out of it;
- is safe to run again: a second run reports everything as already gone.

Save the script anywhere: it doesn't need to be in your torrent folder. Give it
your torrent folder as your host sees it (the script's header names the folder
auditorr sees, your **Local torrent path**), and run it with `--dry-run` first to
see what it would do without touching anything:

```bash
bash orphaned_torrents_delete.sh --dry-run /mnt/user/data/torrents
bash orphaned_torrents_delete.sh /mnt/user/data/torrents
```

Or `cd` into your torrent folder first and leave the folder off.

### Excluding a group

If a group is something you put there deliberately, **Exclude** it instead and
it stops being counted against you. You're shown the exact rules first; they
land in [Config → Excluded Files](configuration.md#excluded-files--folders). An
empty folder you want to keep is excluded the same way, as a folder rule.

A fully selected release folder becomes one folder rule, but only where auditorr
has checked that's safe. Otherwise the group's header says why, and excluding
writes one rule per file:

- **category folder** — the folder shares its name with one at the top of your
  media library (`movies/`, say — where qBittorrent saves single-file torrents by
  default), so a folder rule would hide library files too;
- **shared with a torrent** — the folder also holds files a torrent in your
  client still uses;
- **unchecked files** — it holds files the last scan couldn't check;
- **top level** — the files sit at the top of your torrent folder;
- **not yet checked** — the last scan predates the check; the next one settles it.

A release folder saved with no category directory above it gets a folder rule
like any other.

> Cleanup deals only with files your client doesn't know about. If a torrent
> exists, it belongs to [Triage](#triage) — deleting files under a live torrent
> just makes it recheck and download them again.

**Files still being downloaded are not orphans, even when their path says
otherwise.** Two optional qBittorrent settings move a file away from where the
client's file list says it will end up: *Append .!qB extension to incomplete
files* renames it while it's in flight, and a separate incomplete directory puts
it somewhere else entirely until it finishes. Either one breaks the path match
auditorr uses, so a file being actively written could appear here at whatever
partial size it had reached — and deleting that makes your client error the
torrent and start over. auditorr now accounts for both spellings and follows the
client's own answer for where a torrent's data currently lives. Neither setting
is part of the [TRaSH](https://trash-guides.info/) layout, so a by-the-guide
install was never affected.

**A torrent's part file isn't an orphan either.** When you set some of a
torrent's files to *Do not download*, qBittorrent keeps the parts of them that
share pieces with the files you do download in a hidden file named
`.<torrent hash>.parts`, next to the torrent's folder. No torrent lists it, so it
used to show up here as an only copy. Deleting it leaves the torrent unable to
seed those pieces until a recheck downloads them again. auditorr now treats it as
part of its torrent: File Explorer shows it as excluded, and no workflow lists
it. A part file left behind by a torrent you've removed is still an orphan, and
still shows here.

---

## Triage

**Explains every problem torrent and what to do about it.** This is the busiest
page, because "my torrent isn't imported" has about six different causes and
they need six different responses.

<p><img src="workflow-triage.png" alt="Triage workflow" width="100%" /></p>

| Verdict | What it means | Usual response |
| --- | --- | --- |
| **Dead seed — imported** | The tracker has dropped the torrent, but the file was imported and your library hardlink still holds the data. | Delete via the client. Lossless — the library keeps the file. A single episode at the end of a season? [Find the season pack](#find-the-season-pack). |
| **Dead registration** | This particular registration is dead, but the payload is alive via a working cross-seed or the library copy. | Delete this registration; the data stays. |
| **Unregistered** | The tracker says unregistered, and it was never imported. | Delete, or investigate why it never imported. |
| **Superseded** | Your library already has this title. Sub-grouped by whether the torrent is higher, same, or lower quality than the library file. | Keep the higher one; remove the loser. Same quality? [Force import](#retry-import-vs-force-import). Lower, but you'd rather seed it? [Force import over …](#force-import-over-a-better-file). A season spread over several torrents? [Replace with this pack](#replace-with-this-pack). |
| **Import pending** | Sonarr/Radarr manage the title but no library file exists yet. | Retry import. |
| **Could not check** | A Sonarr/Radarr instance didn't answer, so whether your library holds these is unknown. Only appears while something is unreachable. | Fix the connection and reload. Don't act on these meanwhile. |
| **Not in library** | Neither arr knows about it, under its own title or any alternate title they hold. | Import it, exclude it, or remove it — but note these files are the only copy. |

*Not in library* means "no arr has ever heard of this", so it is deliberately
**unreachable while any arr is unreachable** — those rows go to *Could not
check* instead, under a banner naming the instance. The distinction matters
because that bucket's files are the only copy you have, and "we couldn't ask" is
not an answer. Positive matches are unaffected: a title that *did* resolve still
reads *Superseded* or *Import pending* as normal.

**From the library map.** The red tiles on the Dashboard's library map are
Triage's. A torrent that isn't imported sits in the torrent folder. A dead seed
is drawn on its title in the library, because its file is the library's file:
the torrent seeding it is the only thing that's gone. Click either, or its row
on the *Biggest gaps* card, and Triage opens with the search set to that
torrent. Once you've removed a dead seed's torrent, the next scan shows the
title as not seeded, ready for [Backfill](#backfill) to find a new one to seed.

**Downloads that haven't finished are not listed.** A torrent at 0% has no
library file, which is the literal definition of the Not Imported pile, so the
newest thing in your client used to arrive here at its full final size with a
delete button under it. auditorr now asks your client whether the payload is
actually complete — a separate question from whether the torrent is paused,
seeding or downloading, since a *paused* half-finished torrent looks exactly
like a paused finished one — and leaves unfinished ones alone until they're
done. If your client gives no usable completion figure at all, the row is still
shown, tagged **completion unknown**: a row you can see and judge beats one that
quietly vanished.

Titles are matched against the **alternate titles** Sonarr and Radarr already
store, not just the one they display. That matters for non-English content,
which is almost always released under its original-language name: a season
released as `Nadie.duerme.S01…` resolves to the series Sonarr calls *Nobody
Sleeps*, and reads as *Import pending* rather than *Not in library*. An exact
title match always takes priority.

**A torrent's extra files don't count once its video is in your library.**
Sonarr and Radarr import a release's video and leave its `.nfo`, `.txt`,
artwork, subtitles and sample clip in the torrent folder. Those are part of an
imported torrent, not files waiting to import, so they never make a torrent a
Triage row, and they don't count toward Not Imported anywhere else either. A
torrent with nothing in your library still lists all its files, and one with no
video at all (music, books) is listed as before.

**One verdict per torrent, earned by all of its files.** A season pack is one
decision, but its episodes don't always agree — one may already be in your
library while another is still waiting to import. Every video file is judged,
and the row takes the verdict whose action deletes least (*Could not check*,
then *Import pending*, then *Superseded*, then *Not in library*). A row whose
files disagree says so: `18 files · 3 verdicts`.

**A pack is compared episode by episode.** Each episode is compared with your
library's own file for it, so a season Sonarr upgraded as it aired (some
episodes at 2160p, the rest at 1080p) shows every library quality beside the
row. The row sits under *Higher* if any episode is an upgrade, under *Same* if
any episode matches and none is better, and under *Lower* only when every
episode is lower. Its title names the episodes it holds, like
*Show · S01E01–E02*.

**A row shows the whole torrent.** A row can list only part of its torrent — a
partly imported season shows the episodes that didn't import — while removing
it removes everything. Where the two differ the row says
`10 of 18 files · 40 GB of 72 GB`, and the size beside the row (and in the
selection bar) is the torrent's.

**Two instances holding the same title.** If a 1080p and a 4K Sonarr both have
the episode, the row names both — `on TV · also TV 4K` — and says which one an
import or a force import goes to: the instance whose file is the same quality as
the torrent, when there is one. A row like that never pre-selects a whole
cross-seed group for removal.

Each row also shows when your client added the torrent, and **Dead
Registration** rows say where the data is still alive: your library, a seeding
cross-seed, or both.

### How Triage loads

The page renders immediately from data captured during the last audit, making
zero calls to your torrent client. It then verifies every item's live tracker
health in background batches — rows show `···` until their batch answers.

That's deliberate: tracker health is the one thing that can't be trusted from a
snapshot (a torrent that was dead last night may be fine now), while everything
else can. Recovered torrents disappear from the list as their batch confirms
them. If verification fails you get an explicit "showing audit-time data" notice
and a Retry button, never a quiet guess.

A torrent you've removed from your client since the last scan drops out the same
way, as soon as its batch answers. On qui, a torrent whose instance didn't answer
is left as it was, never treated as gone.

The page lists the largest torrents first, up to a limit; past it, a banner says
how many are shown out of how many.

### Filtering the list

The filter bar above the sections narrows the list without changing what Triage
found. Search matches a title or path. **Trackers** opens a panel where each
tracker can be included (+) or excluded (−). The ranges take a minimum, a
maximum or both: **Seed time**, **Added** (how long ago), **Ratio** and **Size**.

Seed time, added time and ratio come from your client during live verification,
so a row has them only once its batch answers. While a range on one of them is
set, a row without the value is hidden, and the bar says how many rows that is.

The filters only reach the torrents the page loaded. When it holds just the
largest, the bar says how many more weren't loaded: a **Size** maximum there
finds the smallest of the largest, not your smallest torrents.

A range box turns red when its number isn't used: a minimum above the maximum
(nothing matches) or a negative number (ignored). Hover it to see which.

Selecting is limited to what the filter shows: narrowing the filter drops hidden
rows from the selection, so an action never touches a row you can't see. Filters
stay while you move between pages, and through a reload, and a new browser tab
starts without them.

### Retry import vs force import

Three actions get a file into your library, and they differ in who decides.

**Retry import** (it was called *Trigger Rescan*) asks Sonarr/Radarr to look at
the release folder and import what they find, under their own rules. That works
when the arr has no file for the title yet (the *Import pending* case) or when
the torrent is better than the file it holds. It imports by hardlink, so your
torrent keeps seeding.

It can't work when the arr already has a file at least as good. Sonarr and
Radarr compare every candidate against what they hold and refuse anything that
isn't strictly better, including a release of *identical* quality, and a normal
release offered against an existing REPACK. Retrying can't get past that, so
Retry import isn't offered on a row Triage knows is the same quality or lower,
or on a torrent that's already imported or that no arr knows. Where it's
offered and the arr still refuses, the toast gives the arr's reason in plain
words:

> Nothing will import — Not a quality revision upgrade for existing movie file(s)

After a retry the row watches Sonarr/Radarr for the file to land, and clears
the moment it does. A TV row watches the episodes it is for, not the whole series
— Sonarr importing some other episode of a busy show doesn't count — and a check
that can't reach the arr never counts as the file landing.

**Force import · same quality** is the way past that refusal for an equivalent
release. It uses the arr's own *Import Anyway*, replacing the library file with
this release. It appears on superseded items that are the **same quality** as
the file you already have, typically after a trump, where the tracker made you
swap one release for an equivalent one. On a pack, it imports only the episodes
at the same quality, and an episode your library holds better stays as it is. It
acts on every selected row at once, so it never imports a lower release.

**Force import over …** is for a lower release you'd rather seed, with one
confirmation per row. See [below](#force-import-over-a-better-file). For a whole season, use
[Replace with this pack](#replace-with-this-pack).

For anything else, such as a 1080p Remux auditorr ranks below a 2160p WEB-DL
because resolution decides first, use Sonarr/Radarr's own Manual Import.

> Force import and Replace with this pack replace files you already have. They're
> the Triage actions that change your library rather than your torrent client,
> so each one shows you what it will do first.

### Force import over a better file

A torrent can be lower quality than your library's copy and still be the one
you want there: it seeds on more trackers, or it's half the size, or you've
lowered the profile. Sonarr and Radarr won't import it, because it isn't an
upgrade.

Select a superseded movie, or a single episode, that's lower than your
library's file (or whose quality couldn't be compared), and the bar at the
bottom offers **Force import over WEBDL-2160p…**, naming the file it would go
over. With several selected it reads **Force import over library (3)…** and
opens one dialog per row (*1 of 3*, with *Skip*), never all at once. Each
dialog checks your client and Sonarr/Radarr live and says what happens to your
current file:

- **It has another hardlink**, usually the torrent it came from: it stays on
  disk, and nothing is lost. After the next scan, Triage lists that torrent, so
  you can keep seeding it or remove it to free the space.
- **Nothing else seeds it**, so it's the only copy: Sonarr/Radarr deletes it, or
  moves it to its recycle bin, and the release seeds in its place. The dialog
  says so, and *Replace the unseeded file too* is on when it opens. Turn it off
  to keep your file.
- **It couldn't be checked**: nothing is imported.

The import is a hardlink, so the torrent keeps seeding, and nothing leaves your
client. If your quality profile still wants the better quality, Sonarr/Radarr may
upgrade it again, so lower the profile first if you want the change to stick. A
movie torrent's other videos (featurettes, or a collection's other films) aren't
imported, only the one Triage matched to the movie.

### Replace with this pack

Sonarr fills a season as it airs, taking each episode from whichever group or
tracker has it, and upgrades episodes one at a time. By the end, a season can be
spread over several torrents, and a season pack hardlinked over the lot puts it
back on one. Sonarr won't do that itself when the pack is the same quality or
lower than some of what you hold. *Replace with this pack* does.

**Switch seasons over to a pack**, at the top of Triage, is where to start. It
lists each season with a pack in your client, with a **Replace S01 with this
pack…** button, and each season where the tracker dropped two or more of your
singles but no pack is in your client yet, with **Find season pack…** (see
[below](#find-the-season-pack)). Seasons whose singles were dropped come first,
because that's a season that has ended, and the first season's button is the
page's main one. After four seasons the rest fold away.

Select a superseded season pack's row and the bar at the bottom offers the same
replace. With packs of several seasons selected, it opens one dialog per season
(*1 of 3*, with *Skip*). (A single episode has
[Force import over …](#force-import-over-a-better-file) instead.) When two or
more packs of the same season are in your client, Triage recommends one: the
better release, which is also the one Sonarr would keep. Failing that, the one
already supplying more of your library. The dialog opens on it whichever of the
season's rows you selected, and you can switch to the other pack there.

The dialog checks your client and Sonarr live and lists every episode of the
pack:

- **replace**: the pack's file goes over Sonarr's, as a hardlink. A lower-quality
  file replaces yours **only when your library file has another hardlink**,
  usually the torrent you downloaded it from. Your better copy then stays on
  disk, and the dialog names the torrent holding it.
- **already**: your library file already is this pack's.
- **add**: Sonarr has no file for that episode.
- **keep**, with the reason: it couldn't be checked, or Sonarr holds those
  episodes split differently across files.

**Unseeded episodes are replaced too, unless you say otherwise.** Take an
episode where the pack is lower quality and your library file has *no* other
hardlink, so nothing seeds it (usually because you removed its torrent). The
pack goes over that one as well, so the whole season ends up seeded and
hardlinked. Replacing it deletes your current file, since it's the only copy, or
Sonarr moves it to its recycle bin if you've set one. The dialog says which
episodes those are. To keep them as they are, turn off *Also replace N unseeded
episodes* under the list. It's on each time the dialog opens.

Nothing leaves your client. After the next scan, Triage lists what no longer
supplies your library, such as the other pack and the single-episode torrents
behind the old files, for you to remove when they've seeded enough. If your
Sonarr profile still wants the higher quality, Sonarr may upgrade those
episodes again.

A torrent that hasn't finished downloading can't be used, and nothing happens if
your client or Sonarr doesn't answer in full.

### Find the season pack

At the end of a season, a good tracker often removes its single episodes and
posts one season pack in their place. Triage then lists those singles as dead
seeds. Once two or more of a season's singles are dead, the season is listed
under *Switch seasons over to a pack* at the top of Triage, with **Find season
pack…**. Select dead singles and the bar at the bottom offers the same button,
one dialog per season. Backfill has its own *Switch seasons over to a pack*
above a run's results, for the seasons of its single-episode rows.

1. **Your library and your client first.** The dialog lists the season as
   Sonarr holds it, each run of episodes marked seeded or unseeded, then any pack
   of that season already in your client. If one is complete, **Replace with
   this pack…** goes straight to [the replace](#replace-with-this-pack). No
   indexer is searched unless you ask.
2. **Otherwise, Sonarr's search.** Only full-season releases of this season are
   listed. Releases on the tracker your dropped episodes came from are listed
   first, and the first of those is picked for you, because that's usually where
   the pack is. Each release says how it compares with your library (for
   example *same as 4 · lower than 2*).
3. **Grab it.** The grab is refused if Sonarr already has this season in its
   queue, with a *Grab anyway* to override. auditorr then follows the download in
   **Import Jobs**. If Sonarr imports the pack itself because it's an upgrade,
   the job ends there. If Sonarr holds it back, the job says *Downloaded*, the
   panel opens on its own, and **Replace in library…** opens the replace for that
   pack. The job stays for an hour. After that, or after a restart, the next scan
   lists the pack in Triage with its own *Replace with this pack…*.

Nothing goes into your library until you confirm the replace. Removing the dead
singles is Triage's usual removal, which loses nothing because your library holds
their files. Do it before or after.

### Exclude

**Exclude** hides a torrent's files from future audits — it's "stop telling me
about this", not "fix this", and it deletes nothing. You're shown the exact
rules before they're written.

Where auditorr can establish that a folder holds nothing but this torrent's
files, you get **one rule for the folder**. Otherwise you get one rule per file.
Two things stop the folder form being used: the torrent is **partly imported**,
so its release folder also holds the files that imported fine; or the folder
holds something else as well — another torrent, an orphan, or it's a category
directory shared with your media library.

It isn't offered on **Dead Registration** rows at all. Those rows are about a
registration your tracker dropped, but the files under them belong to a
cross-seed that is alive and still seeding — hiding the file wouldn't retire the
registration, and the registration is what needs removing.

### Exclusion suggestions

When torrents hold nothing Sonarr/Radarr will import, Triage offers one-click
filters built from your actual files: a file type (for a torrent with no video
in it), scene sample clips, and full-disc rip structures. Clicking one writes a
real exclusion into
[Config → Excluded Files](configuration.md#excluded-files--folders), where you
can see and undo it. Subtitles and Extras are deliberately never suggested.
Settings makes suggestions of its own after every scan, for whole folders and
disc rips:
see [Suggested from your last scan](configuration.md#suggested-from-your-last-scan).

An exclusion applies everywhere, Cleanup included. A rule like `ext:txt` also
hides a stray `.txt` that no torrent holds, which is exactly what Cleanup is
there to find. You don't need one for a torrent's `.nfo` or sample: once its
video is in your library, those no longer reach Triage.

---

## Dedupe

**Targets duplicate files**: bit-for-bit identical files that don't share an
inode, i.e. two real copies burning two lots of disk space.

Where one copy is in your torrent folder and the other in your library, the two
were never hardlinked: Sonarr or Radarr copied the file when it imported it
(hardlinks turned off, or an import that crossed a filesystem), or it was copied
by hand — to make an upload torrent, say. Linking those two frees the space and
makes the torrent read as imported: the library file stops counting as unseeded,
and your health score rises. Each group says which shape it is — **missing
hardlink**, or **duplicate copies** (the same bytes twice in one folder) — but
not who made the copy, and auditorr doesn't claim either shape is the common one
in your library.

A group is a set of identical files. Every path of each file is listed — a file
already hardlinked into your library shows its torrent path and its library path
together, and a cross-seed shows every tracker directory it sits in. They go
together or not at all, which is what the line under a file with more than one
path means. No copy is marked as the one to keep: the script decides that when
it runs.

The headline says how many files would share a copy and how much that frees
**at most**. It is a maximum because only the script, running on the machine
that holds the files, can tell whether two copies really share a disk and
whether a file has hardlinks auditorr doesn't know about. Nothing is selected
for you.

The **Dedupe badge** in the sidebar counts the groups the page lists as of the
last scan — including any that have changed since. The duplicate figure in your
health score and on the dashboard counts files, so the two numbers differ. If
you add an exclusion rule, the page applies it straight away and the badge
catches up on the next scan (or when you save Config, on a library under
200,000 files).

Most groups carry no label: the script checks every copy when it runs. On a
pooled share (an Unraid share, mergerfs) that includes copies on different
drives — the share makes the link if it can, and the script leaves alone any it
refuses. A group that needs a word says so:

| | What it means | Selectable |
| --- | --- | --- |
| **different disks** | The copies are on separate filesystems. The script links the copies that share one and leaves the rest alone. | yes |
| **could not check** | A file couldn't be read, or one copy sits outside the folder the script runs from and is left out of it. | yes |
| **changed since the scan** | A copy has gone since the last scan. Scan again. | no |

<p><img src="workflow-dedupe.png" alt="Dedupe workflow" width="100%" /></p>

### What the script does

The script is the part that decides, because it runs where the files are. Run it
from the folder it names at the top. For each group it:

1. looks at every listed path again, and leaves alone a symlink, a missing file,
   a file whose size changed, or a file that looks unfinished (sparse — on a
   compressed filesystem, where a finished file can look like that, pass
   `--allow-sparse`);
2. groups the copies by the disk they report, and never tries a link between two
   (a pooled share reports one disk for all its drives — see below);
3. keeps the copy whose owner and permissions most copies share, then the one
   with the most hardlinks. A copy with a different owner or permissions is left
   alone, because every path of a linked file takes the kept copy's;
4. leaves alone a copy with hardlinks the script doesn't list — replacing only
   some of a file's paths frees nothing, and would split a torrent file from its
   library copy. The script lists every path in your torrent and media folders,
   so this is a link outside them (a snapshot, a backup tree) or a path an
   exclusion rule hides, which isn't auditorr's to replace;
5. compares each copy with the kept one byte for byte (`cmp`);
6. makes the new hardlink under a temporary name beside the file, checks that it
   really is a hardlink of the kept copy, then renames it over the original.
   Nothing is removed before its replacement exists, and no path is ever
   missing, so a seeding torrent never sees a gap.

A pooled share (an Unraid share, mergerfs) reports one disk for all its drives,
so the script tries those links and lets the filesystem answer. An Unraid share
can simply make one: it puts the link on the kept copy's drive — creating the
folder there if that drive doesn't have it — and the rename removes the other
drive's copy, leaving that drive's folder behind, empty. Your files look the same
through the share; only which drive holds them changes. Where the filesystem refuses one (a mergerfs pool
can, depending on how it is set up), the script tries the copies that failed against each other, so copies
that share a drive still get linked, and leaves alone whatever is left. A
filesystem that answers a link with a copy or a symlink changes nothing: the
check in step 6 catches it before the rename.

Every file gets an outcome — linked, already linked, left alone (with the
reason), or **FAILED** — and space counts as freed only once every link to a copy
has been replaced. It is safe to run twice: the second run reports everything as
already linked. If a run is interrupted, or a rename fails part-way, nothing is
missing; run it again and it finishes. Like the Cleanup script, it can be kept
anywhere: give it the folder its header names, as your host sees it
(`bash dedupe.sh --dry-run /mnt/user/data`), or `cd` there first.
`--dry-run` checks and compares everything and changes nothing. The script needs GNU `stat` (any Linux,
not macOS), and says up front how much it will read — `cmp` reads both copies of
every file, which on a spinning array can take hours. When it finishes, auditorr
notices the changes and scans again shortly.

### What detection skips

Disc rips generate enormous numbers of identically-sized structural files, so
detection skips excluded files and size groups above 200 files. Each file
remembers at most 10 of its identical siblings; a larger group is still shown
whole, because the page joins what every file remembers. If you rip discs, turn
on the disc-rip exclusion preset and this page gets dramatically more useful.

Files are matched by size, then by a fingerprint of their start, middle and end,
so two encodes that share only a container header and trailer aren't offered.

**Unfinished downloads are never offered**, and this is the one case where the
script's `cmp` check cannot protect you. qBittorrent doesn't pad a file out as
it downloads — it writes a **sparse** file, which reports its full final size
while the parts not yet written read as zeros. Two unfinished files of the same
size whose written parts don't overlap therefore genuinely *are* identical at
that moment: same size, same fingerprint, and `cmp` agrees. Hardlink them and
both torrents write into one file and both are ruined. So detection now requires
your client to confirm a torrent is finished, and anything it can't confirm is
left out — that costs you some disk space you might have reclaimed, which is
the cheaper mistake by a wide margin. The script checks for this itself as well,
leaving alone any file that looks sparse, so it doesn't rest on your client's
answer alone.

---

## Trumped

**Automates the private-tracker trump swap.** A tracker PMs you to say your
release has been replaced; the manual version of this is finding every
cross-seed of the old release, removing them all, and searching for the new one
by hand.

Paste the PM, pick the tracker that sent it, and press **Find torrents &
replacement**. auditorr then does the looking in one go and shows you the whole
swap on one card, with one button to carry it out. Nothing is grabbed or removed
until you press that button.

1. **It reads the PM** for the old and new release names. They stay on the page,
   and you can correct them and search again. If it can't find both, it shows the
   two fields for you to fill in. **Enter titles manually** goes straight to them.
2. **It finds the old release in your client**, live, and expands it into every
   torrent sharing its files, followed all the way through — a torrent sharing
   files with a cross-seed is in the group too. That is the whole set that has to
   go together, listed under **Removing**.
3. **It searches Sonarr/Radarr for the replacement**, finding the title from the
   files the group is hardlinked to and falling back to the new release's name.
   The exact release on the PM's tracker is picked for you, under **Grabbing**.

Then **Grab replacement + remove N torrents** does the swap. The replacement is
grabbed through Sonarr/Radarr **first**, and the old group is removed via the
client only once the arr has accepted it — so a grab that fails leaves your files
exactly where they were. auditorr follows the download into your library — it
shows up in the **Import Jobs** panel at the bottom right, like a Backfill grab —
and re-audits once it actually imports. Every step is reported: if the grab
succeeds and the removal doesn't, you're told the replacement is on its way and
the old torrents are still in your client. **Trump another** under the result
takes you back to an empty PM box for the next one, while Import Jobs keeps
following the last grab.

### When it stops to ask

- **No torrent has the exact name in the PM.** Only an exact name goes on by
  itself, though spellings of one format (`DD+ 5.1`, `DDP5.1`) count as the
  same, and so does a title with or without its colon or apostrophe.
  Otherwise auditorr lists every torrent of that title, the PM's tracker's first,
  with the closest selected for you to check: it can be a different encode you'd
  rather keep. A torrent named like the replacement — a REPACK you've already
  grabbed, say — is listed last and never selected. The replacement is searched
  for once you've settled the torrents.
- **No release has the exact name on the PM's tracker.** Nothing is picked, and
  every torrent release found is listed, that tracker's first, because trackers
  often spell a name their own way (`[Group] Title (BD 1080p…)`). A copy on
  another tracker is never picked for you, since it wouldn't replace yours where
  it was trumped; pick one and the page says so. Usenet releases are left out: a
  scene release often has the exact same name there, and grabbing it would remove
  your torrent without putting a seed back.
- **Sonarr/Radarr has two answers for the title.** If the files point to one
  title and the new name to another, you choose which to search.

Some of the PM's releases not being in your client doesn't stop it: the page says
*Found 6 of the 8 trumped releases*, names the others, and carries on with the
rest. If none are there, there's nothing to remove and it offers the grab alone.
If the replacement is already in your client on the PM's tracker, it's the other
way round: nothing to grab, and the button only removes the old torrents.

If the tracker isn't one of your Sonarr/Radarr indexers, pick **Not in this
list**. The torrents are found the same way, and you choose the release yourself.

### Changing what it picked

**Change** beside *Removing* opens the torrents it found, and picking others
finds their group and searches again. Under *Grabbing*, every other release is
folded under the pick, with a filter box when the list is long, and **Don't
grab** leaves only the removal. Editing a name or the tracker clears the card so
you can search again. If a second Sonarr/Radarr instance also holds the group's
files (a 4K Radarr beside your main one, say), the page says so — `on Radarr ·
also Radarr 4K` — naming the instance the search and the grab go to.

### What to check before you press it

- **Library link.** For each torrent: **✓ linked** — a link to its files exists
  outside the group, normally your library copy, so it survives the removal;
  **✗ only copy** — nothing outside the group holds at least one file, and
  removing it destroys it; **? unchecked** — auditorr couldn't see the file
  (check your torrent path mapping). An *only copy* asks you again, naming how
  much data would be destroyed. This is what makes "delete with files" safe, so
  auditorr checks it rather than assuming it.
- **Incomplete group.** If a torrent that might share these files didn't return
  a file list, the group is marked incomplete and removing it needs your
  acknowledgement. If a torrent-client instance doesn't answer at all, the swap
  stops instead.
- **The tracker's own verdict.** A torrent your tracker already reports as
  unregistered is the tracker confirming the trump.
- **Rows can't be deselected.** Cross-seeds sharing a path point at the same
  files, so removing one with its files breaks the rest. To keep a registration
  on a tracker that hasn't trumped the release, remove the others in your client
  and use **Grab only**.

Right before deleting, auditorr resolves the group **again** — and once more
after the grab, because a replacement saved onto the same files joins the group,
and removing it with its files would delete the replacement. If a torrent has
gone, stopped sharing the files, or joined the group since the page showed it,
nothing is removed. If that happens before the grab, nothing is grabbed either,
and the page shows the group as it is now for you to look at again.

If the replacement may already be in Sonarr/Radarr's queue, nothing happens until
you choose *Grab anyway* or *Don't grab*. A finished download of a different
release that Sonarr/Radarr won't import doesn't count, and stays in its queue.

Pressing the button twice, or retrying a request that never answered, runs the
swap once: the page stamps each press with an id, and the server replays
the first answer instead of grabbing a second copy.

**Grab only** works without
[Workflow torrent deletion](configuration.md#workflow-torrent-deletion-allow_client_delete)
turned on: it grabs the replacement and leaves the old torrents to you. A
replacement already in the arr's queue isn't grabbed twice unless you say so.

Dead seeds in [Triage](#triage) carry a **Trumped? ↗** button that opens this
page with the release filled in — a dead seed is often a trump whose PM you
missed.

<p><img src="workflow-trumped.png" alt="Trumped workflow" width="100%" /></p>

**Matching never silently guesses.** Release names in PMs drift from the real
thing, so unless a name is exact auditorr ranks the candidates and asks instead of
picking one and hoping. Two titles must genuinely overlap, and the
year and season/episode must agree, before quality or release group are even
considered. When nothing genuinely matches, the list is **empty** and you get a
deep link into Sonarr/Radarr to do it manually — never a confident wrong answer.

auditorr never contacts your tracker. Group resolution and deletion happen
through your torrent client; search and grab happen through Sonarr/Radarr.

---

## Prune

**Which titles are safest to delete when the disk fills.** Prune lists the
movies and seasons that take the most space for the least use: not watched by
the people you count, not earning upload on the trackers you pick, and past
every tracker's minimum seed time. It reads plays from Plex's history, and
from Tautulli's too if you use it, merged, so it needs a
[Media Server](configuration.md#media-server-prune) set up in Settings. It's
off until then.

Select titles to [delete them](#deleting-a-title) or to
[ignore them](#ignoring-a-title). Nothing is ever selected for you, and deleting
is off until you allow it in Settings, so you can check the ranking against what
you know of your library first.

### What a row is

A row is a Radarr movie or one Sonarr season, **with every torrent holding its
files**. On a hardlinked library the torrent and the library share one copy, so
deleting only the library file, or only the torrent, frees nothing. A pack
holding three seasons makes the three seasons one row, and a cross-seed of the
same files on another tracker goes with them. *Size* is what deleting the row
would actually free; a file another link outside the row keeps (a second copy
elsewhere, a torrent of something else) is left out of it, and the opened row
says so.

### The three piles

Every movie and season gets a watch class, and the class decides its pile. The
track above the table picks one, or **All**. These are the defaults;
[What's protected](#whats-protected) changes them.

- **Candidates**, ranked: *Abandoned* (started, not finished, untouched for 3
  months), *Done* (finished, not played again in 6 months) or *Shelf* (never
  played, added over 60 days ago).
- **Protected**, each with its reason under *State*, never ranked:
  - *Kept*: a Plex label or a Sonarr/Radarr tag you chose (`keep` by default).
  - *Regular*: finished plays spread over weeks, the latest in the last 6
    months (a kids' show, a sitcom on in the background). Watching a season
    through once doesn't count, however long it took: that's *Watched
    recently*, then *Done*.
  - *Seasonal*: the same film or episode watched again at the same time of
    year, a year or more apart (a Christmas film), until it's skipped two years
    running.
  - *In progress*, *Watched recently*, *Up next* (an unplayed later season of
    a show someone has played in the last 30 days) and *New* (added in the
    last 60 days).
  - *Seed time owed*: a tracker's minimum seed time, set per tracker in
    Settings, isn't met yet.
  - *Last seeders*: two seeders or fewer, counting you, so deleting it could
    leave the torrent with no seeders at all. *Last seeders*, under *What's
    protected*, changes the number, and 0 turns it off.
- **Unknown**: Plex couldn't place the title, or the watch history couldn't
  be read. A title Prune can't read plays for is **never** a candidate:
  "couldn't tell" is not "never watched". A movie is placed by its files, and
  a show by its folder, which has to be the folder Sonarr keeps the series in.
  If a title you know is in Plex lands here, check the Plex paths in Settings;
  the *Test* button there lists each Plex library folder and whether auditorr
  can see it. *Details*, at the top of the page, says how many movies and shows
  were found in Plex, how many plays matched a title (and how many of those
  only Plex's history had), and how many name something Plex no longer lists.

### The table

Each title is a line, with its rank and score, its state, its size, how long
it's gone unplayed, how much of it was watched, what it uploaded, its seeders,
how long it's been seeded and when it was added. *Unplayed for* counts from the
last play, or from when the title was added if nobody ever played it.

**The bar under a value says where the title stands in your library**: how much
of it the title is further out than, protected titles included. A longer bar is
always more reason to prune: bigger, unplayed longer, uploaded less, or older.
The furthest 10% are in bold, with a cyan bar. Titles that tie share a bar, so
when half your library uploaded nothing, *0 B* is ordinary and its bar is short.
A bar is faded when your ranking gives that column no weight. *Typical title*,
the first line, is the middle of your library. A library of fewer than 20
titles is too small to compare, so it has neither.

**Click a heading to sort by it**, and again to turn it round. The rank and
score stay the ranking's, and *# Score* goes back to that order. A value auditorr
doesn't know sorts last either way.

**Click a title to open it.** It says in a sentence or two when it was played and
added, where it's seeding and what it uploaded, then why it's in the state it's
in. *How it scored* adds the score up: what each of the four things gave, out of
the most its weight allows. Under that are its torrents and, for a pack, its
seasons.

**Find a title** looks in every pile at once, and tells you when the match is in
*Ignored titles* or hidden by a filter. Titles you've selected stay at the top of
the table while you search, filter and sort, so what you're about to act on is
always on screen. A narrow window shows fewer columns; the rest are in the
opened title.

### Ranking

*Rank by* weighs four things against each other: the space a row frees, how
little it's watched, how little it uploaded, and how long it's been in the
library.

| Rank by | Puts first |
| --- | --- |
| **Watched** (default) | What nobody watches any more |
| **Seed-first** | What isn't earning; anything uploading stays down the list |
| **Space saver** | The biggest, with watching and upload still counted |
| **Custom** | Your own weight for each: *Off*, *Low* or *High* (three times *Low*) |

*Measured by* sets what the figures count, in every ranking. *Size by: Per file*
ranks by the average file, so one oversized film comes before a long season of
small episodes, and the *Size* column and filter then measure that too.

Upload is counted over 7, 30, 90, 180 or 365 days (*Upload over*), on every
tracker or on the ones you pick (*Upload on*). auditorr starts recording each
torrent's upload the first scan after you set up Plex. Your torrent client
keeps only each torrent's total, not when it was uploaded, so until auditorr
has a window's worth of its own records, the part of a window before them is
worked out from what the client does keep:

- A torrent with no activity since before the window starts uploaded nothing
  in it. That's exact, so it can count as *No upload*.
- Otherwise its upload before the records start is spread evenly over its
  life, from when it was added up to its last activity: its lifetime average.
  A figure that includes this is marked **≈**.

The first scan also notes each torrent's last activity once, so a torrent that
was idle for months and then picks up a peer still counts as idle before then.

**Filters** are the bar above the table, and apply in every ranking:

- *Plays*: never played, not finished, or finished.
- *Upload*, on the picked trackers in the window: *None* keeps the titles that
  uploaded nothing (a title not seeded there at all included), *Some* the rest,
  and *Not seeding* only those with no torrent seeding there. A title whose
  torrent the client couldn't be asked about is in none of them, since its
  upload isn't known.
- *Not played for* at least so long, and *Size* between two figures.

An *Unknown* title is left out while *Plays* or *Not played for* is set, and the
page says how many were. Filters decide what's ranked, and so what's in
[Leaving Soon](#leaving-soon-in-plex). Searching and sorting don't.

### What's protected

*What's protected*, in the ranking card, sums up which classes are candidates and
what the seeding rules hold back. Open it for every watch class, in the order a
title is tested against them (it takes the first that fits), with its rule,
how many movies and seasons are in it now, and its **prune priority**:

- **Never** keeps the class protected. You can still pick one of its titles by
  hand and [delete it](#deleting-a-title).
- **Low** and **High** make it a candidate. The longer nobody's played a title
  (or, never played, the longer it's been in the library), the sooner it ranks,
  and Low counts half as much as High. So a High title nearly always comes first,
  but a Low one left alone for two years passes a High one put down in the last
  few months.
  How much the priority counts against size, upload and age is the ranking's:
  high in *Watched*, low in *Seed-first* and *Space saver*, yours in *Custom*.

By default *Abandoned* is High, *Done* and *Shelf* Low, and the rest Never.
If what you'd delete first is a show nobody started, set *Shelf* to High; if
nobody in your house rewatches anything, *Regular* can be a candidate too.
*Unknown* and *Kept* take no priority: a title Prune can't read is never a
candidate, and *keep* is yours.

Each rule's numbers are set where the rule says them: how many months make a
title *Done* or *Abandoned*, how long a title is *New*, the span that makes a
show *Regular*. **A play counts as finished at 85%** of it by default (it's
Tautulli's own default); Plex's history only lists plays it counted as
watched. *Put the classes back to their defaults* undoes every change to them.

Below the classes are the seeding rules: *Last seeders*, and *Seed time owed*, with
a link to each tracker's minimum in Settings. All of these hold in every ranking.

Your ranking choices are kept in your browser. The trackers picked and every
filter are kept only until you close the tab, so one left from last week never
hides a title. While a filter is on, the page says how many titles it's showing.
The search and the sort start fresh each time you open the page.

### Ignoring a title

Some titles will always look like good candidates and you'll always want to keep
them. Select them, in any pile, and press **Ignore**: they leave the list in
every ranking, and Prune won't delete them. **Ignore whole show** covers every
season of the show, including ones you don't have yet. If one season of a pack is
ignored, the whole row goes, since the row could only be deleted whole.

*Ignored titles*, above the list, has them all. Select one there and press
**Stop ignoring** to put it back. The list is kept by auditorr rather than your
browser, so it's the same on every device. A title you ignore while it's in
[Leaving Soon](#leaving-soon-in-plex) is taken out of it straight away; stopping
ignoring one doesn't put it back in (an update does, if it's still in the top).

To keep a title everywhere rather than only here, use a *keep* label in Plex or a
*keep* tag in Sonarr/Radarr. Those still show under *Protected*, with the reason.

### Leaving Soon in Plex

**Leaving Soon**, a card of its own under the ranking, puts the top candidates
in a *Leaving Soon* collection in Plex, so the people who watch can see what may
go and ask you to keep something. It takes the candidates in
your ranking's order and through your filters, however the table is sorted or
searched. Pick how many (**Top 10**, **20**,
**50** or **100**) and they go in; pick **Off** and the collections are deleted.
Ignored and protected titles are never candidates, so they're never in it, and
ignoring a title that's already in it takes it out. If Plex can't be reached
then, the page says so, and the next **Update in Plex** takes it out.

- **One collection per Plex library**: movies in your movie library's, and a
  season of a show in your TV library's (the season, not the whole show).
- **On everyone's Home**: each collection is shown as a row on the library's
  Recommended, your Home and the Home of everyone you share the server with.
  Plex allows that only with Plex Pass on the server owner's account. Without
  it the collections are still made, under each library's *Collections*, and
  the page says they aren't on Home. If you take one off Home in Plex, an
  update won't put it back.
- **Plex changes only when you pick, or press Update in Plex.** Change the
  ranking and the collection stays as it was; the card says what has moved
  since (titles in it that aren't in the top now, titles in the top that aren't
  in it, titles that have left the library) and offers **Update in Plex** to
  make it the top again. Each title in it says when it went in.
- **A collection you made yourself is never changed**, even one called
  Leaving Soon: auditorr only touches the ones it made. If one of those is
  deleted in Plex, the next update makes it again.
- Plex shows a collection in its own order (by title, unless you change the
  collection's sort in Plex), not in the ranking's.

Leaving Soon is a notice: deleting a title doesn't need it to have been in the
collection. **Deleting one takes it out**, once its library files are gone (see
[Deleting a title](#deleting-a-title)).

### Deleting a title

Two settings allow it, both off by default:
[Library deletion](configuration.md#library-deletion-allow_library_delete) for
the files in your library, and
[Workflow torrent deletion](configuration.md#workflow-torrent-deletion-allow_client_delete)
for the torrents. Both are needed for a title that has a torrent, because
deleting either half alone frees nothing.

You can delete a candidate, or **a title that only its watch class protects**, if
you pick it yourself. The box at the top of the table selects candidates only, and
the check says why each title you picked by hand was protected before you confirm.
A title that's *Kept*, *Unknown*, owes seed time or is down to its last seeders can
only be ignored: change what holds it back, or delete it in Sonarr or Radarr.

**1. The check.** Select up to 50 titles and press **Delete**. Nothing is
deleted yet: auditorr reads Plex, Sonarr/Radarr, your torrent client and the disk
as they are now, and lists what can go and what each title frees. A title is left
out, with the reason, when:

- someone is playing it, or it's been watched since the list was built;
- you've ignored it, or it has your *keep* label or tag;
- Sonarr or Radarr doesn't answer, or has a download for it in its queue, or its
  library files aren't the ones the last scan saw;
- a torrent was added to its files since the last scan, one of its torrents isn't
  complete, or your client didn't give every file list, so another torrent could
  be using them;
- it still owes a tracker seed time, or has no more seeders than *Last seeders*
  allows;
- a link outside the title holds every file, so deleting it would free nothing.

If Plex or your client doesn't answer, nothing can be checked and nothing can be
deleted. The check works with both settings off too, as a way to see what would
go.

**2. The delete.** After you confirm, auditorr takes the titles one at a time and
checks each again first. One that changed since you confirmed is left alone. For
the rest:

1. Sonarr or Radarr unmonitors the title, so nothing grabs it again.
2. Sonarr or Radarr deletes its library files.
3. auditorr checks the torrents once more, then your client removes them with
   their files.
4. If the title is in [Leaving Soon](#leaving-soon-in-plex), it's taken out of
   the collection in Plex, and a collection left empty is deleted. If Plex
   doesn't answer, the title's row says so and the delete still counts as
   done; the next *Update in Plex* takes it out.

The library goes first on purpose. If something fails part way, the files are
still in your torrents, the torrents are left alone, and the row says how far it
got. You can close the dialog, or the page, and the delete carries on; *Stop after
this title* ends it between titles.

**Recycling bins.** If Sonarr or Radarr has a recycling bin set up, deleted library
files move there, and their space comes back only when the bin is emptied. The
dialog says so, and counts that space as *later*.

**Bringing one back.** The title stays in Sonarr or Radarr, unmonitored. *Deleted
titles*, above the list, has the last 200 with what each freed. Select one and
press **Re-grab**: Sonarr or Radarr monitors what it monitored before, plus every
episode that had a file, and searches for it by its own quality profile. Sonarr
skips a series that isn't monitored at all, and the page tells you when that's
why.

## Deleting torrents safely

Client-side deletion is off until you enable
[Workflow torrent deletion](configuration.md#workflow-torrent-deletion-allow_client_delete).
Once on, it's worth understanding what happens to files.

Cross-seeding comes in two shapes, and they behave differently:

- **Shared path** — several torrents registered against the *same* file. Delete
  that file and every one of those torrents breaks.
- **Distinct hardlinks** — each torrent has its own path, all pointing at the
  same data. Delete one link and the others are fine.

auditorr resolves every torrent's live file list and deletes a torrent's files
only where it has **established** that nothing staying in your client uses them:

- torrents are compared by the files they hold, never by size — a cross-seed
  carrying one extra `.nfo` counts — and a cross-seed of a cross-seed counts too;
- a shared-path cross-seed that stays keeps its file; a distinct-hardlink one
  drops only its own link;
- wherever auditorr **couldn't check** — a torrent's file list didn't load, a
  neighbouring torrent's didn't, or there were more near matches than it checks
  at once — the torrent is removed and **its files are kept**. The dialog says so
  before you confirm. The worst that can leave is an orphaned file, and Cleanup
  checks your client again before it will delete one.

**What the dialog shows is what happens.** When you confirm, auditorr checks the
groups again. If a cross-seed joined or left, or a torrent shown keeping its
files would now have them deleted, nothing is removed and the dialog shows you
the new answer. A change towards keeping files goes ahead, and the result says
so. The **Remove** button itself states the outcome — *keep files*, *and their
files*, or *delete files of N*.

Afterwards auditorr looks at your client again. Rows whose torrent is gone
clear; a torrent that is still listed, or sits on an instance that didn't answer,
stays, marked **removal unconfirmed**, until the next scan.

[Prune](#deleting-a-title) uses the same checks and is stricter about them: since
the point is to free the space, a title whose files it can't be sure about is left
out whole, rather than having its torrents removed and the files kept.

The confirmation dialog shows every torrent's hash, tracker, seeding time, size
and file paths, and marks each one's files as deleted or kept, with the reason —
so "deleting one is always safe for the others" is never something you have to
assume.
