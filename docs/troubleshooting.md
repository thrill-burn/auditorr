# Troubleshooting

Headings are the symptom, not the subsystem. Find the one that sounds like your
problem.

If nothing here fits, [file an issue](#reporting-a-problem) — there's a
one-command way to include everything needed to diagnose it.

---

## The UI won't load, or everything returns 401

**Most likely:** you reach auditorr from outside its own network, and you
upgraded to 1.7.1.

Before 1.7.1, leaving `AUDITORR_SECRET` unset disabled authentication entirely
and served anyone who could reach the port. Now, with no key set, only local
clients are served and everything else is refused.

Full explanation and fixes — including Tailscale, VPNs, and reverse proxies — in
[Remote access](remote-access.md#everything-returns-401-after-upgrading). Short
version: set `AUDITORR_SECRET`, or add your tunnel's range to
`AUDITORR_TRUSTED_NETWORKS`.

---

## Hardlinked Media shows 0%

**Cause:** your library and torrent folder don't share files. Either you're not
using hardlinks, or auditorr can't see that you are.

Hardlinked Media is 70 of the 100 health points by default, so this one number
sinks the whole score.

> **Removing torrents once seeding finishes?** Then this is expected, not a
> fault — the media file outlives its torrent, so it has nothing left to be
> hardlinked to. Turn the component down or off in
> [Health Score → Weighting](configuration.md#weighting) rather than working
> through the checks below.

**Check, in order:**

1. **Are you actually hardlinking?** This requires your downloads and library to
   be on the **same filesystem**, with your client and arrs configured for
   hardlinks rather than copy — the
   [TRaSH Guides layout](https://trash-guides.info/File-and-Folder-Structure/).
   If your media and torrents are on different disks or shares, hardlinks are
   impossible and this score cannot rise.
2. **Is both trees mounted into the container?** auditorr can only detect a link
   between files it can both see. Mount the shared parent (`/data`), not the two
   subfolders separately from different sources.
3. **Do the path mappings match reality?** If your client reports save paths
   that don't correspond to what auditorr sees, check
   [Path Mappings](configuration.md#path-mappings).

A useful confirmation: open **Media**, click any file you know is seeding. If
its hardlink siblings are listed, detection works and the number is telling you
the truth about the rest of the library.

---

## Everything shows as Orphaned or Not Imported

**Cause:** path mapping, almost always.

auditorr matches torrents to files by path. If your client reports
`/downloads/torrents/…` and auditorr sees the same files at `/data/torrents/…`,
nothing lines up, so every torrent looks like it has no file and every file
looks like it has no torrent.

**Fix:** set **Remote torrent path** to the prefix your client reports and
**Local torrent path** to what auditorr sees — see
[Path Mappings](configuration.md#path-mappings). The **Fetch from qBittorrent**
button fills in the remote side by inspecting your actual torrents.

---

## Scans keep getting killed, or scanning stopped on its own

**Symptom:** Audit History shows runs marked `aborted`, or automatic scanning
has quietly stopped happening.

**Cause:** the container ran out of memory during a scan and was killed. A
killed process can't log anything, so auditorr detects it after the fact: it
writes a marker at scan start and removes it on exit, and a marker still present
at boot means the previous scan died.

After **two consecutive** killed scans auditorr stops scanning automatically —
both the startup audit and the watchdog — so it doesn't sit in a restart loop
forever. It stays paused until a **manual scan completes successfully** — that's
**▶ Run Audit**, at the foot of the Config page.

**Fix:**

1. Raise the container's memory limit. Large libraries genuinely need it, and
   the peak is during a scan, not at rest.
2. Exclude what you don't need audited. Disc rips are the usual culprit — turn
   on the disc-rip preset in
   [Excluded Files](configuration.md#excluded-files--folders).
3. **Scan less often.** A scan is the peak-memory moment, so the fix for
   repeated kills is often fewer scans rather than more headroom. On a large
   library the watchdog can trigger a full re-walk every few minutes during
   sustained downloading — raise its cooldown substantially or turn it off and
   let the 6-hourly scheduled audit do the work. See
   [Large libraries](configuration.md#large-libraries-turn-the-watchdog-down-or-off).
4. Trigger a manual scan to clear the pause once you've made room.

The debug report's memory section records peak RSS per scan and which phase each
aborted scan died in, which tells you whether you're close to the limit or far
over it.

---

## A scan refused to save its results

**Symptom:** the Dashboard's **Last scan** card says *Refused*, a line at the top
of the Dashboard says the numbers are from an earlier scan, the status message
starts with *Source anomaly*, and every figure still describes the last scan that
completed.

That is deliberate. "Orphaned" is not something auditorr reads off a file — it
means *no torrent in your client claims this path*, worked out by joining your
client's answer to what is on disk. A scan whose view of either is implausible
would rewrite your file lists, health score and change log with a fiction, and
some of that can't be taken back. So auditorr keeps the last good scan and tells
you which check failed:

| The message says | What it means | What to do |
|---|---|---|
| …instance(s) did not answer, or listed only part of their torrents | a qui instance failed, qui shows it as disconnected, or its listing stopped short of the total it advertised | get every instance connected and answering, then scan again. An instance you no longer use can be disabled in qui, and auditorr leaves it out |
| …would not report their files, and their payload could not be found on disk | more than a quarter of your torrents' file listings failed | check [Path Mappings](configuration.md#path-mappings), and that the client is answering |
| The torrent client reported N torrent(s), down from… | far fewer torrents than lately — a real removal, or a client that lost its session | if the drop is real, run a **manual scan** to accept it |
| The torrent client accounted for no files at all… | the client answered with nothing while your torrent folder is full | as above |
| The torrent/media folder is not there | the folder isn't mounted into the container | fix the mount, then scan again |
| …folder(s) at a category or release level could not be listed | a permissions problem | give the user auditorr runs as read access to it. Recycle bins, snapshots and `lost+found` are [always left out](configuration.md#always-ignored), so they never cause this. Any other folder that's meant to stay unreadable can go in [Excluded Files & Folders](configuration.md#excluded-files--folders) instead |
| The torrent/media folder holds N file(s), down from… | far fewer files than lately — a real deletion, or a mount that came back empty | if it's real, run a **manual scan** to accept it |

**A manual scan accepts a change; it never accepts a failed read.** A library
really can shrink, and a manual scan is how you say so. But asking for a refresh
doesn't make an unanswered instance, an incomplete listing or a missing folder
any more readable, so those refuse however the scan was started, and the message
says what to fix instead.

Counts are compared against the **largest of the last seven days**, not just
against the previous scan, so a client losing torrents in instalments is caught
rather than accepted 40% at a time. Accepting a drop by hand restarts that
window from the scan you accepted.

**If a folder wasn't mounted yet at startup**, auditorr retries at one, two and
five minutes before recording a failure — an array or a network share can take
that long. A scan is otherwise next attempted on the scheduled interval, so if
you fixed a mount, start a scan yourself rather than waiting for it.

The **Last scan** card on the Dashboard shows the last saved scan's report: how
many instances answered, whether every torrent's file list was read, how many
files each folder held and whether any couldn't be listed. When the scan found
folders you may want to exclude, an *Exclusions* line says how many, and
*Review* opens them in Settings (see
[Suggested from your last scan](configuration.md#suggested-from-your-last-scan)). The debug report's
`source_health` section carries the same report, the reference counts and the
last refusal.

---

## A scan finished but "could not be saved"

**Symptom:** the status message says *the scan finished but could not be saved*,
and Audit History shows an `error` run.

A scan stores its results in one go: the file lists, the health score, the change
log, the upload history, your Rounds progress and the counts the next scan is
checked against all land together, or none of them do. When saving fails part-way
— the data volume filled up, or became read-only — **nothing from that scan is
kept**, and every page still shows the last scan that completed, whole.

It used to keep whatever had been written before the failure, so a page could
end up joining half of one scan to half of another: a file shown as unseeded in
Backfill and not imported in Triage at the same time, or an upload chart with a
spike that never happened.

**What to do:** check that the volume mounted at `/app/data` is writable and has
free space, then start a scan. The failed run doesn't count towards the
crash-loop breaker — auditorr declined to save, it didn't crash — so automatic
scanning carries on.

---

## One day's upload is far higher than your trackers show

**Symptom:** a day on the upload chart shows terabytes, where your usual day is
gigabytes, and the trackers' own stats show nothing like it.

Upload per day is the difference between scans: each one records how much every
tracker's torrents have uploaded in total. When a scan couldn't get the tracker
list for some torrents, it filed their upload under no tracker. Their trackers
seemed to drop for one scan, and when the next scan put the upload back, the
chart counted it as new. This happened most often when auditorr started while
your client was still starting.

Since this fix, a scan like that is left out of the upload stats and the day is
measured from the scan before it to the scan after it. Days recorded before the
fix keep their wrong figure until you remove the scan that caused it:

1. Open `http://<your-host>:8677/api/upload_snapshots?days=30`. Find the entry
   on that day with an `Unknown` tracker where your trackers' `uploaded` figures
   are lower than in the entries before and after it. Copy its `taken_at`.
2. Remove that one entry, using its `taken_at` as both ends of the range:

   ```bash
   curl -X POST http://<your-host>:8677/api/upload_snapshots/delete \
     -H 'Content-Type: application/json' \
     -d '{"from": "2026-03-14T12:30:00.000000", "to": "2026-03-14T12:30:00.000000"}'
   ```

   If you set `AUDITORR_SECRET`, add `-H 'X-Auditorr-Secret: <your key>'`.

The answer should say `"deleted": 1`. The scan stays in Audit History. Only its
upload figures are removed.

---

## Sizes don't match Unraid, or Seeding size doesn't match your tracker

**Symptom:** the library map's *On disk* or *Free* reads lower than Unraid's
Main tab, or a tracker's *Seeding size* on the Trackers page reads lower than
the tracker's own site.

**Units.** auditorr counts 1 TB as 1,024 GB, as Windows, qBittorrent and most
tracker sites do (qBittorrent and many trackers label it TiB). Unraid and drive
makers count 1,000 GB to the TB, so the same space reads about 10% larger in
Unraid. Neither figure is wrong. Hover *On disk* or *Free* on the library map
for the same note.

**What Seeding size counts.** It's the files on disk that a tracker's torrents
are seeding, each file counted once, including torrents queued to seed or being
checked. A tracker adds up every torrent's full size, so it reads higher when
two of your torrents on it share files (a season pack and its episodes, say),
and it counts torrents saved outside your torrent folder, which auditorr
doesn't scan. Stopped torrents aren't counted.

---

## A torrent is registered on more than one qui instance

**Symptom:** removing a torrent in Triage, or confirming a group in Trumped, says
*registered on more than one instance* and names them, and nothing happens.

The same torrent can be added to two qui instances — two clients seeding it, or
one copy on each of two disks. Those are two separate registrations: each has its
own upload total, can sit at its own save path, and can be removed without the
other. auditorr treats them that way. Triage lists each one on its own row,
Trumped shows both in the group with the instance beside each, and a removal
checks that *the registration you removed* is gone rather than whether the
torrent is still anywhere.

Where a request names the torrent but not which instance holds it, auditorr
refuses rather than picking one. **What to do:** act on the row for the instance
you mean, or remove the extra registration in qui first.

Two things follow that you may notice:

- **Files are kept if another instance still uses them.** Removing one
  registration of a torrent that two instances share at the same path keeps the
  files, because the other one is still seeding them.
- **Upload totals count each instance**, since each really did upload. Seeding
  size counts the files on disk once where two instances share them, and twice
  where each instance has its own copy.

A single qBittorrent or a single qui instance can't register a torrent twice, so
none of this applies there.

---

## Memory usage stays high after a scan

This is expected and is not a leak.

Large scans allocate a lot, and the C allocator does not return freed pages to
the operating system afterwards — so the container's reported memory stays at
its high-water mark even though the data is gone. auditorr explicitly asks the
allocator to release memory after every scan and after each heavy page load,
which helps, but does not always bring the number all the way down.

The way to tell the difference: the debug report's memory timeline samples
allocated *blocks* alongside RSS. Climbing blocks means a real leak. Flat blocks
under high RSS is the allocator holding pages, which is harmless.

Worth reporting if allocated blocks climb steadily across hours.

---

## auditorr uses 100% CPU and logs "Inotify queue overflowed"

This is version 1.8.2 only. **Upgrade to 1.8.3**, which fixes it. The log
shows these lines several times a second, for as long as the container runs:

```
[WARNING] Inotify queue overflowed; filesystem events were lost
[WARNING] Inotify queue overflowed; reconciling recursive watches below b'/data/media'
```

The 1.8.2 image included a new release of watchdog, the library auditorr uses
to watch your folders, that gets stuck in a loop on libraries with a few
thousand folders or more. If you can't upgrade yet, either:

- go back to 1.8.1 (`ghcr.io/thrill-burn/auditorr:1.8.1`), or
- turn the watchdog off under **Config → Watchdog & Scheduled Audits** and
  save. The loop stops as soon as you save, and the scheduled audit keeps
  your results current.

---

## Cleanup never lists empty folders

**Symptom:** the Dashboard's **Last scan** card says *Empty folders: not looked
for*, and Cleanup says your client's folders didn't load.

Cleanup offers an empty folder only once it knows every folder your client saves
into, so it never offers one a category is about to fill. If your client's
settings or categories can't be read, it offers none rather than guess.

**With qui**, versions of auditorr before this fix read qui's newer way of
answering for those settings (since October 2026) as one they couldn't use, so
no scan looked for empty folders. Upgrade, and the next scan does. If it still
says *not looked for*, the container log has a line starting
`qui[<instance>]: preferences or categories` saying why.

---

## Changes don't trigger a re-scan

**Check first:** the watchdog is enabled, and you've waited out the cooldown
(default 60 seconds after the *last* change).

**If it never fires:** filesystem event delivery is unreliable over NFS and some
bind-mount configurations, which is common on Unraid. auditorr can't receive
events the kernel doesn't send.

**Workaround:** lower the **scheduled interval** so periodic audits cover you,
and treat the watchdog as a bonus. See
[Watchdog & Scheduled Audits](configuration.md#watchdog--scheduled-audits).

**Also normal:** automatic scans defer while you're actively using a workflow
page, up to about ten minutes. A scan you expected during a long Triage session
may simply be waiting for you to finish.

---

## Can't connect to qBittorrent or qui

**Test Connection** distinguishes the common causes — bad credentials, host
unreachable, and timeout are separate messages.

- **Host format:** include scheme and port, e.g. `http://192.168.1.10:8080`.
  Not just the IP.
- **`localhost` won't work** from inside the container — it means the container
  itself. Use the host's LAN address, or the container name if they share a
  Docker network.
- **qBittorrent:** if you've enabled "Bypass authentication for clients on
  localhost", that doesn't apply to auditorr; it needs real credentials.
- **qui:** the API key comes from qui, and only instances that are connected,
  have local filesystem access, and use hardlinks or reflinks are eligible.

---

## File Explorer or Trackers is empty

File lists are built during an audit and stored separately from the dashboard
summary. If you've just installed or just upgraded, **run one audit** and they
populate.

If they're still empty afterwards, the audit is finding no files at all — that's
a path problem, not a display problem. See
[Everything shows as Orphaned](#everything-shows-as-orphaned-or-not-imported).

---

## Duplicate Files says 0, but I know I have duplicates

Duplicate detection is deliberately capped, because uncapped it becomes
quadratic on disc-heavy libraries and exhausts memory:

- Excluded files are skipped entirely.
- Groups of more than 200 same-size files are skipped — this is what disc rips
  produce.
- Each file records at most 10 sibling paths. A larger group is still shown
  whole, because the page joins what every file remembers.

Anything your torrent client hasn't confirmed as **finished** is skipped too, on
purpose: two half-downloaded files can look identical, and hardlinking them ruins
both. See [What detection skips](workflows.md#what-detection-skips).

Also note the definition: duplicates are identical files that **don't share an
inode**. Two paths that are already hardlinks to one file are not duplicates —
they're the thing you want.

---

## Triage says "verification failed"

Triage renders from audit-time data and then confirms live tracker health in
background batches. That message means the batches couldn't reach your torrent
client — the rows shown are real but their health is as of the last audit.

Press **Retry**. If it keeps failing, your client is unreachable or slow to
respond; check it directly and use **Test Connection** in Config.

The page never guesses: it will tell you it's showing stale data rather than
silently present it as current.

---

## A movie shows twice in Plex, or Prune says Plex can't place it

**Symptom:** a title Sonarr or Radarr has shows up twice in your media server,
or under another title's name, or Prune lists it under *Unknown* with *Plex
lists none of its files*.

The file is probably hardlinked into a second folder in your library that no
arr holds, and your media server reads that folder as a title of its own. The
Dashboard's **Last scan** card counts these as **Extra links**; click *Show* to
see them in Media, where the file's info button lists the other paths. Delete
the extra link if it's a leftover (it frees no space, since the arr's copy is
the same file), or exclude its folder in Settings if it's meant to be there.
Have your media server rescan the folder afterwards.

---

## Triage says "Not in Library" for something Sonarr/Radarr definitely has

Almost always a **title in another language**. Non-English content is released
under its original-language name while your arr stores the English one, so
`Nadie.duerme.S01E01…` and *Nobody Sleeps* look like two unrelated titles.

auditorr matches against the **alternate titles** Sonarr and Radarr already hold
for every item, which is where translated and AKA names live, so this should
resolve on its own and show as *Import pending* instead. If it still reads *Not
in Library*, open the series or movie in your arr and check its alternate titles
— if the release name isn't among them, the arr can't match it either, which is
usually why it never imported.

> Treat *Not in Library* as "nothing in your library holds this", not as "this is
> junk". A torrent that was never imported has no hardlink anywhere else, so its
> files are the only copy and deleting them loses the data.

---

## Triage shows a "Could Not Check" section

One of your Sonarr/Radarr instances didn't answer when the page was built, so
auditorr could not establish whether your library holds these. They are **not**
*Not in Library* — that verdict means no arr has ever heard of the title, and no
arr was able to say.

A yellow banner at the top of the page names the instance and the error. Two
shapes:

- **Could not be read** — the instance was unreachable outright.
- **Answered with only part of its library** — Sonarr needs one request per
  series, and some of them timed out. The episodes of those series are exactly
  the ones that would otherwise read as "no arr has heard of this".

Fix the connection (Config → Sonarr/Radarr → Test) and reload. Don't act on rows
in this section meanwhile: nothing there has been checked, and a not-imported
torrent's files are the only copy you have.

Other rows are unaffected — a title that *did* match still reports *Superseded*
or *Import Pending* normally. One thing to know while a banner is showing:
*Import Pending* can be over-reported, because a file that really did import
looks unimported when the library list couldn't be read. Retrying its import is
harmless either way.

---

## Retry import doesn't import anything

*Retry import* was called *Trigger Rescan* before. Read the toast: it carries
Sonarr/Radarr's actual answer rather than a blanket "rescan triggered". Two
answers are common:

**"Not an upgrade for existing movie file"** or **"Not a quality revision
upgrade"**: the arr already has a file for this title and won't replace it with
something equal or worse. Retrying will never change that. Triage no longer
offers Retry import on a row it knows is the same quality or lower, so you'll
mostly see this where it couldn't compare the two. If the release really is
equivalent (a trump replacement, typically), use
[Force import](workflows.md#retry-import-vs-force-import) instead. If it's lower
and you want it in your library anyway, to seed it, use the row's
[Force import over …](workflows.md#force-import-over-a-better-file).

**"No matching title — the file could not be identified"** — the arr couldn't
tell what the release is from its name. Import it by hand from the arr's own
Manual Import, or fix the naming.

If nothing happens at all and no reason is given, auditorr couldn't reach the
arr to ask; check **Test Connection** in Config.

> Retry import imports by hardlink and leaves the torrent seeding. It will never
> move your file out from under the client.

---

## The score dropped and I didn't change anything

Open **Changes**. Every audit records a file-level diff against the previous
one, kept indefinitely, so you can see exactly which files appeared, vanished,
or changed status between any two runs.

Common innocent causes: an import completed (files move), a tracker went down
(torrents become unregistered), or a large download finished and hasn't been
imported yet.

---

## Backfill's Root Folders shows only "Other"

The folder filter's options are the root folders configured in Sonarr and Radarr, and a
file is grouped under **Other** when it isn't inside any of them. If *everything*
is under Other, auditorr either couldn't read the root folder lists — they're
fetched alongside your library, and a failure there is only logged, because all
it costs you is the filter — or your files sit outside every root folder the arr
reports. Nothing about the search depends on this filter: **All** still searches
everything.

---

## Half my library is invisible to Sonarr/Radarr features

Symptoms cluster: Backfill offers candidates from only one of your libraries and
its **Root Folders** list is missing entries, Triage can't tell superseded
torrents from unknown ones, deep links work for some files and not others.

If you run **more than one Sonarr or Radarr**, this was a bug in v1.7.2 and
earlier: the *Additional Sonarr/Radarr instances* list replaced the primary
Sonarr/Radarr fields instead of adding to them, so your main pair was ignored —
while their settings stayed on the Config page and still passed their own test
button. **Upgrading is the entire fix**; there's nothing to re-enter.

To confirm which instances auditorr is actually reading, use Config →
Integrations → **Test Arr Connections** (the button below the instance list, not
the per-service Test buttons above it). It prints one line per connection with a
managed file count and a sample path. Every instance you run should be listed,
and none should read `0 managed files`.

---

## The Duplicate and Excluded filters vanished from File Explorer

They moved, in v1.7.3. **Status** now holds only what is genuinely a status —
All, Seeding, Orphaned — and *Duplicates* and *Excluded* sit beside it as their
own `+` / `-` toggles: `+` for only those files, `-` to drop them, neither for
the old behaviour.

The point of the split is that they combine. As chips you could only ever pick
one, so asking for *orphaned* left everything else unconstrained and **orphaned
but not excluded** could not be expressed at all — which matters if you use the
orphaned view as a list of releases you could upload, since one excluded `.srt`
was enough to keep a release you had already seeded in the list, and in tree view
its whole folder with it. That question is now *Orphaned* plus `-` on Excluded.

The **Excluded** toggle also shows how many excluded files are mixed into your
current view when it isn't constraining it, which is the quickest way to notice
that's what you're looking at. Its starting position comes from
[Hide excluded files from the explorer](configuration.md#hide-excluded-files-from-the-explorer);
moving it in the toolbar lasts for the visit, not beyond it.

---

## Sonarr/Radarr buttons open the wrong thing, or nothing

auditorr deep-links into your arrs by matching the file's path to their library.
If the arr sees the library at a different path than auditorr does, the lookup
fails.

Set **Remote path** for that integration to the path *as Sonarr/Radarr sees it*
— see [Integrations](configuration.md#integrations).

---

## Links open an internal IP I can't reach

You access Sonarr or Radarr through a reverse proxy or Tailscale, but the `↗`
links send you to `http://192.168.x.x:8989` — the address auditorr itself
connects on.

Set an **External URL** for that service. It's the bottom section of Config →
Integrations, collapsed by default:

- **URL** stays internal — that's what auditorr connects to, and routing
  it through the proxy would push every scan through it too (and break entirely
  if the proxy enforces SSO).
- **External URL** is your public address, and is used only to build links.

Must include the scheme: `https://sonarr.example.com`, not
`sonarr.example.com`. There's no Test button — use the **open ↗** link beside
the field, since the only thing worth testing is whether *your* browser reaches
it. Full detail in
[External URLs](configuration.md#external-urls-reverse-proxy).

---

## A page says "This page stopped with an error"

That's a bug in auditorr, not in your setup. The page couldn't be drawn, so it
shows the error and where it happened instead of going blank. The sidebar still
works, so you can move to another page.

**Try again** redraws the page, and **Reload page** reloads the whole app. The
page also tries again by itself after the next scan. If the sidebar or a dialog
failed rather than a page, the message covers the whole window and reads
*auditorr stopped with an error*.

The error is also written to the server log, so it appears in `docker logs` and
in the debug report. Please [report it](#reporting-a-problem) with the debug
report attached.

---

## Reporting a problem

auditorr can produce a diagnostic report designed to be pasted publicly:

```
http://your-host:8677/api/debug/report
```

It includes runtime and memory stats, sanitized configuration, scan state and
crash evidence, recent audit runs, and the last few hundred log lines. It also
names the build it came from (the commit and the branch or tag), so a report
from the `experimental` image can't be mistaken for one from a release.

It deliberately does **not** include credentials. Hostnames, IP addresses and
API tokens are redacted, and so are your trackers' names and your indexers'
names, which become `<tracker>`. Your media file and folder names are replaced with
stable short hashes — so files can be correlated through the report without
being readable. Generic structure (`/data/torrents`, `Season 01`, real file
extensions) is preserved so the report is still useful.

Attach it to a
[GitHub issue](https://github.com/thrill-burn/auditorr/issues) along with what
you expected to happen. That's usually enough to skip the entire first round of
back-and-forth.
