# Configuration

Almost everything is configured in the **Config** tab of the web UI and stored
in auditorr's database — not in environment variables. The handful of variables
that do exist are listed at the [bottom of this page](#environment-variables).

Settings are validated before they save; if something is rejected the UI tells
you which field and why.

---

## Torrent Source

auditorr reads your torrents from one of two backends.

| Setting | Notes |
| --- | --- |
| **Source** | `qBittorrent` (direct) or `qui` (aggregates several clients). |
| **Host** | Full URL including scheme and port, e.g. `http://192.168.1.10:8080`. |
| **Username / Password** | qBittorrent only. |
| **API key** | qui only. |
| **Workflow torrent deletion** | Opt-in. Off by default — see below. |

Use **Test Connection** after filling these in. On success auditorr reports the
client's version and, for qui, how many instances it found and how many it can
scan, which is the quickest confirmation that it's talking to the right instance.

Stored credentials are never returned by the API — they read back as
`__stored__` and are only overwritten when you type a new value.

### External URLs (reverse proxy)

**If the Sonarr/Radarr links already take you to the right place, skip this
section and leave these fields blank.** Blank means "same as the URL above",
which is what auditorr has always done.

A Sonarr or Radarr **URL** is the address auditorr *connects to*. It's also, by
default, the address your browser is sent to when you click one of the `↗`
links or *Open in Sonarr/Radarr*. Those are usually the same. They aren't if you
reach your apps through a reverse proxy or a Tailscale domain, and there's no
single value that works for both: the internal address gives you links your
browser can't open, and the public one routes every scan through the proxy — or
fails entirely if there's an SSO layer in front of it.

So they're two separate settings. Find **External URLs (reverse proxy)** at the
bottom of Integrations:

| Field | What it's for |
| --- | --- |
| **URL** | The address **auditorr** connects to. Keep this internal. |
| **External URL** | The address **your browser** uses. Only what `↗` links point at. |

Notes:

- Must start with `http://` or `https://`. A bare `media.example.com` is
  rejected, because a browser reads it as a path inside auditorr rather than
  another host.
- Subpaths work: `https://media.example.com/sonarr` is fine.
- auditorr **never** fetches the external URL. It's a link target and nothing
  more — no API call, no connection test, no scan traffic.
- There's no Test button for it, because the only meaningful test is whether
  *your* browser can reach it. Fill it in and use the **open ↗** link beside the
  field.
- Additional Sonarr/Radarr instances each get their own **External URL** field
  on their card.

### Workflow torrent deletion (`ALLOW_CLIENT_DELETE`)

Default **Disallowed**. While disallowed, no workflow can remove a torrent from
your client; the Triage delete button isn't shown at all.

When allowed, Triage and Trumped may call the client's delete endpoint on
torrents you have explicitly selected, behind a confirmation dialog that lists
every hash, tracker, and file path involved. [Prune](workflows.md#deleting-a-title)
needs it too, to remove a title's torrents; its dialog lists titles, each with
its torrent count and trackers. See
[Workflows](workflows.md#deleting-torrents-safely) for how file deletion
interacts with cross-seeding.

---

## Path Mappings

auditorr, your torrent client, and Sonarr/Radarr may each see the same files at
different paths. These settings reconcile that.

| Setting | Default | Meaning |
| --- | --- | --- |
| **Media path** | `/data/media` | Your library, as auditorr sees it. |
| **Remote torrent path** | `/data/torrents` | Your torrent folder as **the torrent client** reports it. |
| **Local torrent path** | `/data/torrents` | The same folder as **auditorr** sees it. |

If your client runs in another container with different mounts, remote and
local will differ — auditorr substitutes one prefix for the other when matching
torrents to files on disk. If both containers use the TRaSH layout under
`/data`, they are the same and you can leave them alone.

Both paths must be mounted into the auditorr container. Read-only is
recommended and is what the published templates use.

---

## Watchdog & Scheduled Audits

| Setting | Default | Meaning |
| --- | --- | --- |
| **Watchdog enabled** | On | Re-audit automatically when the filesystem changes. |
| **Watchdog cooldown** | 60s | Quiet period after a change before scanning. Minimum 10. |
| **Scheduled interval** | 360 min | Periodic audit regardless of filesystem activity. Minimum 10. |

The cooldown exists so that an import writing hundreds of files triggers one
audit rather than hundreds. On busy libraries, raise it.

Both automatic triggers defer while you are actively using a workflow page, so
a background scan can't land in the middle of a Triage session. Manual scans
and the startup scan ignore that — explicit intent always wins.

> On Unraid, filesystem events over NFS or certain bind mounts can be
> unreliable. If the watchdog never seems to fire, lean on the scheduled
> interval instead — see
> [Troubleshooting](troubleshooting.md#changes-dont-trigger-a-re-scan).

### Large libraries: turn the watchdog down, or off

This is the setting most worth revisiting once your library gets big. Two costs
scale with size:

- **One inotify watch per directory.** Both trees are watched recursively, so
  the watch count tracks your directory count — consuming kernel watch slots
  (`fs.inotify.max_user_watches`) and the memory behind them. The debug report's
  `runtime.inotify` shows your current count against the kernel limit.
- **Every trigger is a full re-walk.** There is no incremental scan. A change
  anywhere means both trees are walked again, and a scan is also auditorr's
  peak-memory moment.

The debounce restarts on each new event, so a long import or download run keeps
pushing the scan out rather than firing repeatedly. But once activity settles
the full audit runs, and after it finishes further triggers are suppressed for
whichever is longer — your cooldown, or the duration of the scan that just ran.
On a library where a scan takes several minutes, sustained write activity can
therefore produce a re-audit every few minutes, all day.

**Recommendation:** on large libraries, raise the cooldown into the tens of
minutes (1800 = 30 min is a reasonable starting point), or turn the watchdog off
entirely. The scheduled audit already runs every 6 hours by default — four full
audits a day is plenty for a health dashboard, and **▶ Run Audit** at the foot of
the Config page is always there when you want fresh numbers immediately.

If you keep it on, the cooldown is the dial that matters: it is the minimum
quiet period before a scan fires, so a larger value both batches more changes
into a single audit and puts a floor under how often scanning can happen at all.

---

## Integrations

Sonarr and Radarr are optional. Without them auditorr still audits, scores, and
generates scripts; what you lose is import awareness, quality comparison, and
the search-and-grab half of the workflows.

| Setting | Meaning |
| --- | --- |
| **Sonarr / Radarr URL** | Base URL, e.g. `http://192.168.1.10:8989`. |
| **API key** | From Settings → General in the respective app. |
| **Remote path** | The library path *as Sonarr/Radarr sees it*, if it differs from auditorr's. |
| **External URL** | Optional. Where *your browser* reaches it, if that differs — see [External URLs](#external-urls-reverse-proxy). |

Multiple instances are supported — add them under **Additional Sonarr/Radarr
instances** when you run, say, a 4K Radarr alongside a 1080p one. Those are read
*alongside* the primary Sonarr/Radarr fields above, not instead of them, so the
primary pair stays in use. Listing the same server in both places is harmless —
it's read once. Each connection carries its own Remote path and External URL, so
a split library behind a proxy links correctly per instance.

> **In v1.7.2 and earlier** the additional-instances list replaced the primary fields
> rather than adding to them, so filling it in switched your main Sonarr and
> Radarr off while their settings stayed on screen and still passed their test
> button. If you run more than one instance, upgrade — there is nothing to
> re-enter, and your counts will move on the first scan afterwards.

---

## Media Server (Prune)

[Prune](workflows.md#prune) needs to know who watched what. Plex says which
movies and shows it has, where their files are, and every play it counted as
finished; Tautulli, if you use it, adds every play with how far it got. With
both, Prune reads both and merges them, so a play either one recorded counts
once, including plays from while Tautulli wasn't running. Prune is off until
Plex has an address and a token, and its list comes from the next scan after
that.

| Setting | Meaning |
| --- | --- |
| **Plex URL** | e.g. `http://192.168.1.10:32400`. |
| **Plex Token** | Plex's `X-Plex-Token`. Plex's support article *Finding an authentication token* shows where it is. Use the server owner's: Prune only reads with it, except for [Leaving Soon](workflows.md#leaving-soon-in-plex), which makes and changes its own collections when you pick how many on Prune. |
| **Plex Media Path** | Your library folder as Plex sees it, if it differs from auditorr's (Plex in its own container, say). |
| **Auditorr Media Path** | The same folder inside auditorr. Blank means the Media Path. |
| **Tautulli URL / API Key** | Optional. Without Tautulli, plays come from Plex's own history alone, which records finished plays only, so *Abandoned* and *In progress* can't be told apart from never played. With it, Prune reads both, and needs both to answer. The key is under Settings → Web Interface in Tautulli. |
| **Keep Label in Plex / Keep Tag in Sonarr/Radarr** | A title with this Plex label or arr tag is never a candidate. `keep` by default. |

**Test Plex and Tautulli** checks both, and lists each Plex library folder
with the folder auditorr reads it as, and whether it's there. A folder that
isn't found means the two path fields don't match yet; every title under it
would read *Unknown* on the Prune page.

**Whose plays count.** *Everyone*, or *The accounts I pick*: load the accounts
and tick the people whose watching should keep a title, leaving out a guest or
an account that only samples things. Until you tick someone, everyone's plays
count. The accounts come from Tautulli when it's set up, and from Plex
otherwise; if you switch between them, pick again. Plex numbers accounts its
own way, so a play only Plex recorded is matched to a Tautulli account through
the plays both recorded; one whose account can't be matched still counts, and
the Prune page says how many. Account names are shown on
this card and nowhere else, and never go into the debug report.

**Seed-time minimums.** Each tracker from your last scan, with **Seed at least
… days**: a title whose torrent on that tracker hasn't seeded this long is
protected (*Seed time owed*). Set it to your tracker's hit-and-run rule. Which
trackers' upload counts toward a title earning its keep is picked on the Prune
page itself, since it changes from day to day.

### Library deletion (`ALLOW_LIBRARY_DELETE`)

Default **Disallowed**. While disallowed, Prune can list titles and check what
deleting them would free, but deletes nothing.

When allowed, Prune may have Sonarr and Radarr unmonitor the titles you select and
confirm, and delete their library files. auditorr still doesn't write to your
media folder itself, so its mount can stay read-only. A title's torrents also need
[Workflow torrent deletion](#workflow-torrent-deletion-allow_client_delete). See
[Deleting a title](workflows.md#deleting-a-title) for what's checked first and
what happens in which order.

Save with the page's Save button, like every other setting.

---

## Health Score

The score is out of 100, split across four components:

| Component | Default points | How it's earned |
| --- | --- | --- |
| **Hardlinked Media** | 70 | Directly proportional: the share of your library size that is hardlinked to a torrent. |
| **Orphaned Torrents** | 10 | Full marks at zero; falls to zero when orphaned size reaches the threshold below. |
| **Not Imported** | 10 | Same shape, on torrent data with no library file. A torrent's `.nfo`, artwork and sample don't count once its video is in your library. |
| **Duplicate Files** | 10 | Same shape, on bit-identical files that don't share an inode. |

### Weighting

The donut at the top of the Health Score settings controls how the 100 points
are divided. The numbers are **relative** — only their proportions matter, so
you can type whatever expresses your priorities and the points column always
totals 100. The defaults happen to sum to 100 already, so an untouched install
reads its weights and its points as the same four numbers.

Set a category to `0` to stop scoring it. It still appears on the dashboard with
its size, count and trend — the points figure just reads **Not scored** instead.
At least one category has to stay above zero.

Scores read as **Great** (≥ 90), **Good** (≥ 75), **Fair** (≥ 50), **Poor**
below that, whatever weighting you choose.

> Changing the weighting changes what the number means, so your score history
> will step on the day you change it. The chart is not re-computed retroactively.

### If you remove torrents once seeding finishes

A common setup has Sonarr/Radarr or qBittorrent delete a torrent once it meets
its seeding requirement, and the torrent-folder hardlink goes with it. The media
file stays healthy, but it no longer has a torrent partner — so **Hardlinked
Media**, 70 of the 100 points by default, collapses.

If that's deliberate, turn **Hardlinked Media** down or off. The remaining
categories carry the score.

Doing that does **not** blind auditorr to broken imports, which is the usual
worry. The failure that actually costs you disk — an arr that *copied* instead
of hardlinking — leaves a second, bit-identical file with a different inode in
your torrent folder, and that is exactly what **Duplicate Files** detects. What
you give up is only the signal that a file has no torrent partner at all, which
in this workflow is the normal, intended state.

There is no way for auditorr to detect this workflow on its own: once the
torrent and its hardlink are gone, a deliberately cleaned file and a failed
import look identical on disk. That's why it's a setting rather than something
auto-detected.

### Thresholds

The three thresholds (`OR_RATIO`, `NI_RATIO`, `DUP_RATIO`) are each a fraction
of your **total torrent size**, default `0.01` — one percent. So with 10 TB of
torrents, the default gives you a 100 GB allowance for orphans before that
component's points are fully gone. Valid range is `0.001` to `1.0`.

Raise a threshold if you knowingly keep something around and are tired of being
marked down for it. Lower it if you want the score to react earlier.

Hardlinked Media has no threshold — it scores in direct proportion to how much
of your library is hardlinked.

> At the default weighting, Hardlinked Media is 70 of the 100 points, so a
> library that doesn't use hardlinks scores near zero no matter how tidy it is.
> That's intentional — see
> [Troubleshooting](troubleshooting.md#hardlinked-media-shows-0). If it's
> deliberate rather than a misconfiguration, reweight it as described above.

---

## Excluded Files & Folders

Exclusions are auditorr's only filtering mechanism. An excluded file is left out
of scoring, workflows, and duplicate detection — nothing is ever hidden from you
silently.

Maximum 100 patterns, 200 characters each. Lines starting with `#` are comments.

### Suggested from your last scan

Apart from the files [always ignored](#always-ignored), what's worth excluding
depends on your setup, so each scan looks for it and lists it at the top of this
card, with what it found:

- **A torrent category nothing reaches your library from**, such as games,
  software or books with no app that hardlinks them. Every file in it counts as
  not imported and is a Triage row. It's suggested when at least two of its
  torrents have finished downloading, none of its files is in your library, and
  other categories' files are. If nothing anywhere is hardlinked, that's usually
  a wrong path in the settings above, so nothing is suggested.
- **A library folder neither Sonarr nor Radarr manages**, such as home videos or
  music ripped from CDs. Nothing in it is seeded and no workflow can act on it,
  but it counts against *Hardlinked*. It's suggested only when every Sonarr and
  Radarr answered on that scan and another library folder does hold their files.
- **Full-disc rips** (`BDMV`, `VIDEO_TS`), when one is found and its
  [preset](#presets) is off.

**Add rule** puts the rule in the list below it, and **Turn on** lights the
preset. **Not this** stops a suggestion coming back. Nothing changes until you
click **Save Settings**, and the new rules apply from the next scan. Each
**Undo** takes back what its button did.

A folder's rule is its full path in the container, such as
`literal:/data/torrents/games/`, because the usual layout uses the same folder
names in both trees: `music/` alone would hide `torrents/music` and
`media/music` together. If a category folder also holds orphaned files, the
suggestion says how much, since excluding the folder takes them out of Cleanup
too.

When the scan found something, the Dashboard's **Last scan** card has an
*Exclusions* line with **Review**, which opens this card.

### Pattern syntax

| Pattern | Matches |
| --- | --- |
| `Featurettes` | A bare word matches any **path segment** with that exact name, at any depth. |
| `data/torrents/games` | A path matches that subtree. Works against both container-root and host-style paths. |
| `*.srt` | Glob, matched against the filename and against individual path segments. |
| `ext:.nfo` | By file extension. The leading dot is optional. |
| `name:@eaDir` | An exact file or folder name — stricter than a bare word only in that it never partially matches. |
| `contains:sample` | The text appears anywhere in the normalized path. |
| `literal:movies/Film [2020].mkv` | That exact file, with no glob interpretation at all. |
| `literal:movies/Some Release/` | That exact folder and everything under it. Same rule, subtree form. |

Bare words are the friendly default: `Extras` excludes every `Extras` folder
without you needing glob syntax. Use `contains:` when you need to match
mid-segment text like `Sample` inside a filename.

**Saving warns about a rule that can't match.** A path you typed containing `[`
is read as a pattern, where `[SubsPlease]` means "any one of those letters", so
the rule excludes nothing with that name. Config saves it as written and shows a
warning suggesting `literal:`. Rules the matcher takes as a folder prefix (ending
in `/` or `/**`) and typed rules (`ext:`, `name:`, `contains:`, `literal:`) aren't
affected, and `*` or `?` aren't warned about — in a rule you typed yourself they
are usually meant.

**`literal:` is for paths that contain glob characters**, which release names
routinely do. Without it, `anime/[SubsPlease] Show - 01 [1080p].mkv` is read as a
character class and matches nothing at all, and `movies/Film*.mkv` matches
`Film2.mkv` and `FilmXYZ.mkv` as well as itself. This is what the **Exclude**
buttons on Cleanup and Triage write, so you will mostly see it rather than type
it. It is case-sensitive on the path, and — like every other path rule — it
matches whether you write the path relative (`movies/…`) or absolute
(`/data/torrents/movies/…`).

### Always ignored

Two kinds of file are excluded on every install, and aren't configurable.
They still appear in File Explorer marked as excluded, and count in Cleanup's
Excluded box, so nothing is hidden from you; auditorr just never offers to act
on them.

**Filesystem tombstones**, `.fuse_hidden*` and `.nfs*`. When a file is deleted
while a process still has it open, the filesystem can't free it, so it renames
it out of the way and drops that name when the last handle closes. FUSE (Unraid
user shares) and NFS both do this. The file has already been deleted; what's
left is bookkeeping for a delete that hasn't finished, and it disappears on its
own. Treating one as media meant offering to deduplicate a file against itself,
or to delete something already deleted. If one is sticking around, a process is
usually holding a handle open and needs restarting.

**Operating-system and NAS clutter**, which belongs to whatever made it rather
than to any torrent. A Mac browsing a share leaves `.DS_Store` in every folder
it opens, and each one used to show up in Cleanup:

| Kind | Names |
| --- | --- |
| Desktop files | `.DS_Store`, `._*`, `.directory`, `desktop.ini`, `Thumbs.db`, `.goutputstream-*`, `.#*`, `~$*` |
| Trash and recycle bins (folders) | `.Trashes`, `.Trash-*`, `.Recycle.Bin`, `.recycle`, `#recycle`, `@Recycle`, `$RECYCLE.BIN` |
| Snapshots (folders) | `.snapshot`, `.snapshots`, `#snapshot`, `.zfs` |
| Thumbnails and metadata (folders) | `@eaDir`, `.@__thumb`, `.AppleDB`, `.AppleDouble`, `.TemporaryItems` |
| Filesystem (folders) | `lost+found`, `System Volume Information` |

Names match in any case, and a folder's rule covers everything inside it. The
list is [qui's Orphan Scan](https://getqui.com/docs/features/orphan-scan)
default ignores, plus QNAP's and Synology's own folders. Two of qui's are left
out on purpose. Its `..*` rule would also hide a real release whose name starts
with two dots, such as `...And Justice for All`. And `*.parts` / `*.!qB` files
are already handled: they count as part of their torrent while it's in your
client, and show up in Cleanup once it's gone.

Because these folders are excluded, an unreadable recycle bin or `lost+found`
never stops a scan.

### Presets

Two preset groups save you from writing common rules by hand:

- **Disc rip structures** — `BDMV`, `VIDEO_TS` and friends, for full-disc rips
  whose thousands of structural files would otherwise dominate duplicate
  detection.
- **Media server files** — Plex, Jellyfin, Emby, Kodi and UMS metadata and
  artwork directories.

Each group has an **All** option. When the whole group is on, **All** is the
only option lit; click it again to switch the group off.

### Hide excluded files from the explorer

Off by default: excluded files still appear in File Explorer, marked as
excluded, so you can see what your rules are doing. Turn it on once you trust
them.

This sets the starting position of the **Excluded** filter in File Explorer, and
you can override it for a single visit from the toolbar there — `+` to see only
excluded files, `-` to hide them. The setting wins again the next time you open
the page.

### Where exclusions come from

Besides typing them here, exclusions are written by the **Exclude** buttons on
the Cleanup and Triage pages, by Triage's one-click suggestions, and by the
[suggestions from your last scan](#suggested-from-your-last-scan) above. Everything
those buttons add lands in this list, visible and editable.

Both Exclude buttons show you the exact rules before writing them. What they
build depends on what you selected:

- A folder that holds **nothing but what you selected** becomes one `literal:`
  subtree rule.
- **Loose files** — anything sitting directly in a category directory such as
  `movies/`, which is where qBittorrent saves single-file torrents by default —
  get one rule each. A category directory is never excluded as a folder: it is
  shared with your media library and with every other torrent under it, so one
  such rule would take the whole category out of scoring.
- A **partly-imported torrent** in Triage also gets one rule per file, because
  its release folder holds the files that imported successfully too.

Depth is not what decides this. A release folder sitting directly under your
torrent directory — no category directory in between — still gets the folder
form, provided nothing else lives in it.

They enforce the 100-pattern / 200-character limits above and tell you what they
refused, rather than writing a list this page would then refuse to save.

---

## Appearance & Audit History

**Appearance** switches between dark and light themes, and sets the page width.
**Full width**, the default, runs pages edge to edge. **Readable** keeps them to
a laptop's width on a large screen, so a row's title and its details stay
together. Both settings are saved in your browser rather than on the server, so
each screen you use auditorr on can have its own.

**Audit History** lists recent runs with trigger, duration, resulting score, and
status. Runs marked `aborted` are scans that were killed mid-flight — usually
the container running out of memory. See
[Troubleshooting](troubleshooting.md#scans-keep-getting-killed-or-scanning-stopped-on-its-own).

---

## Environment variables

Set these on the container; they can't be changed from the UI.

| Variable | Default | Effect |
| --- | --- | --- |
| `AUDITORR_PORT` | `8677` | Port the app listens on inside the container. |
| `DATA_DIR` | `/app/data` | Where the SQLite database and config live. Must be persistent. |
| `AUDITORR_SECRET` | *(unset)* | Access key. Once set, required from every client. See [Remote access](remote-access.md). |
| `AUDITORR_TRUSTED_NETWORKS` | *(unset)* | Extra CIDRs treated as local, e.g. `100.64.0.0/10` for Tailscale. |
| `AUDITORR_REQUIRE_AUTH` | `false` | Require the access key even from local clients. |
| `AUDITORR_DB_TIMEOUT` | `60` | Seconds a database write waits while a scan is saving its results before giving up. A scan saves everything in one step and holds the write for well under a second, so this only needs raising on very slow storage. |

`MALLOC_ARENA_MAX=2` is set in the image itself to limit how much memory the
allocator holds after a large scan. Don't override it unless you're
investigating a memory problem.
