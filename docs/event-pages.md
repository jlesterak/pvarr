# Event pages and scheduling

[Back to the README](../README.md)

## Event pages

An event page is one page that links to several sources for the same event.
Paste it into **Event page** on the new-recording form
and press **Find 3 streams** — or just press **Start Recording Session**,
which runs the same check first when no stream link has been entered. PVArr:

1. fetches the page — plainly, then with a browser-compatible HTTPS client, then (only
   if `PVARR_FLARESOLVERR_URL` is set) through
   [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr);
2. picks out the links that could be streams: links to other sites, embedded
   players, m3u8 references, and sub-pages *below* the event page. Navigation,
   share buttons, images and links to bare homepages are ignored, and so is
   any other site linked more than five times (a sister site's menu, not
   streams), and obvious ad or click-tracking hops (paths like `/ad/...`,
   `/click/...`, `visit.php` with nothing stream-like in them). No site is
   known by name, so this keeps working when the domains rotate;
3. runs the normal probe on up to 40 of them, six at a time, and stops
   after about a minute (plus the page fetch: up to about three and a half
   minutes in all when FlareSolverr is involved, with its default 120 s cap);
4. collects up to six that work (in page order) — or, if those six all
   play one feed relayed by different sites, keeps probing down the page
   (up to ten working links) for one that plays a different feed —
   **measures each one** —
   real resolution and frame rate (ffprobe on one segment, headers only),
   bitrate, and *headroom*: how much faster than real time its segments
   download — and puts the best three into the slots, best first. A stream
   under 1.5× real time ranks below every stream that keeps up, whatever its
   resolution, because it would stall and fail over. When several sites
   relay the same feed, bitrates within 0.5 Mbps count as equal and the
   faster delivery wins. Streams are measured one at a time (together they
   share your connection and the numbers stop meaning anything), and all the
   measuring stops after 20 seconds, even if a server is trickling data.
   Each stream gets its own share of that time (at least 8 seconds), and a
   download still unfinished after the time it may take to keep up marks the
   stream too slow, so one slow stream cannot use up the budget. A stream
   not measured at all ranks below the measured ones that keep up and above
   the ones that do not. A segment that is not video (an error
   page served as a 200) does not count as measured, and a resolution
   ffprobe actually saw beats one the playlist merely claims.
   **Picture check.** PVArr also decodes 1.5 s of one segment per stream
   (FFmpeg `blockdetect` on every third frame at 540p, one thread under
   `nice`: about 1 s of CPU on a desktop, several on a Raspberry Pi) for how
   blocky it is. Streams are compared with each other only: one more than
   20% blockier than the cleanest stream that keeps up is marked `soft
   picture` and ranked after the clean ones, ahead of resolution. A starved
   re-encode at 720p can look far worse than the broadcast it was made from
   at 648p, at the same bitrate. A stream far cleaner than all the others
   (by over 40%) is most likely showing something else, such as a
   "starting soon" card, so the next cleanest is the yardstick instead. The
   check is skipped when the measuring budget runs short, times out, or
   cannot decode the segment; such a stream counts as clean, and so does
   every stream when only one was checked.
   **Preferred channels.** `PVARR_PREFERRED_CHANNELS` (comma-separated,
   strongest first) is matched as whole words against each link's row text
   on the event page (a table row or list item holding the link, otherwise
   the text from the link to the next one) and its URL. A match is probed first and ranks above
   every other stream that keeps up, before the picture check and
   resolution, unless it measures below `PVARR_PREFERRED_MIN_HEIGHT`
   (default 720 lines; 0 = any): then it is ranked like any other stream,
   and the Find list says so. The Find list shows each link's row text in brackets; most
   rows carry a site's own branding, so a preference only helps on pages
   that name the broadcast.
   **Backups come from different real sources where possible.** Several
   sites often relay one origin feed through numbered edge servers; as
   failover those are one source, because they die together. PVArr compares
   the playlist each link really plays (ignoring the edge server's number and
   any token; a generic path such as `/live/index.m3u8` keeps the exact
   host), keeps the best stream as the primary, then takes the best stream of
   each *other* source, preferring ones that keep up but taking even a slow
   independent one over another copy of the primary, and only then fills the
   last slot with another edge of a source already held. The result line
   counts every link on the page by what it turned out to be: working
   (and how many real sources those come from, with how many links each),
   not video, failed (a playlist was found but its segments were refused),
   unresolved (no playlist found, usually a player built in JavaScript) and
   not checked. With the [browser sidecar](browser-sidecar.md) set up and
   fewer than three working links (or all from one source), unresolved
   links get a second look in a real browser: during a recording
   up to 4, one at a time, 45 s at most in all; with nothing recording up to
   12, two at a time, 3 min at most (a scheduled recording that already has
   a working link keeps to 4 links and 45 s, so its start is not held back); one it resolves is marked `found by the browser sidecar`
   in the log and treated like any other link. Each link in the list carries its source letter, and the
   list marks each `same source as pick N`. A link whose sampled segments
   are all something other than video (an image, an HTML page) is never
   picked: its playlist works, but FFmpeg cannot record it. That check
   needs measuring on, and segments packed at a byte range inside a larger
   file are read at their range, so those still count as video. The list under
   the button shows each measurement, e.g. `works, pick 1: 720p · 1.8 Mbps
   · 8.6x real-time`. `PVARR_RANK_STREAMS=0` turns measuring off: then the
   first three that work fill the slots in page order. Links on private/LAN
   addresses are never followed from a public page, and neither are
   playlists or segments that point there.

Each slot gets the stream *page* (not its m3u8) and no headers, so failover
re-resolves a fresh token and fresh headers exactly as if you had pasted the
page yourself. The list under the
button shows every link checked and why each was rejected.

The three stream slots are hidden by default behind **Enter stream links
manually**, which is always there for pasting an m3u8 or a stream page
directly. They open on their own whenever they hold something — after **Find
3 streams** fills them, or when **Record again** pre-fills them — so a link
that is about to be recorded is never out of sight.

**Pages that need your browser session.** Some event pages answer with an
anti-bot check (for example Cloudflare's "verify you are human") instead of
the page. PVArr never attempts or solves interactive captchas. You can lend it
your own browser session instead: click **Page needs your browser session?**,
open the page in your own browser, then copy that browser's `Cookie` header
(for Cloudflare it contains `cf_clearance`) and its `User-Agent` from DevTools
into the two fields and try again. Pasting the whole `Cookie: ...` header line, a row from
DevTools' Application > Cookies table, or just the `cf_clearance` value all
work. The cookie is used for the event page only and, for an immediate
check, is not stored (a [scheduled](event-pages.md#scheduling-a-recording) check keeps it
until the start time). It is
tied to your browser's User-Agent and IP, so it works best when PVArr runs on
the same network. If the page still answers with the check, the error says whether the
cookie held `cf_clearance` and whether a User-Agent was pasted. One common
catch: your browser reached the site over IPv6 but the container uses IPv4,
so the site sees two different addresses. A stream *link* behind such a check is
simply skipped.

If you run FlareSolverr, see [FlareSolverr](flaresolverr.md).

Only one event-page check runs at a time; a second one while it is busy gets
`429`. A scheduled check counts too, so pressing Find just as a schedule
starts can get `429` ("a scheduled recording is checking its event
page") for a minute or so; the schedule itself waits its turn. A running
recording re-checking its page does the same ("a running recording is
re-checking its event page").

## When sources die mid-recording

A recording started with something in the **Event page** box (whether or not you pressed **Find 3 streams**), or by a schedule, remembers the page, along with the cookie and User-Agent you gave for it. If two of its sources die (or its only source, for a single-link recording), PVArr checks the page again in the background and puts fresh working links into the dead slots. Each fresh link is probed again just before it goes in, the same way a connect probes it; one that no longer plays is dropped (the card log says so) and the next is tried, and if none plays the failed source keeps its slot, since a source that freezes now and then beats one with nothing playable. Links the recording already holds are skipped, so it reads further down the page rather than finding the same ones again. The source currently recording is never touched. It checks automatically at most once every 10 minutes, and skips a turn rather than queue when another page check is running, so it never delays a scheduled start. Every swap is logged on the recording's card. The card log also lists the page's links that gave no playlist (usually a player that builds its URL in JavaScript), so you can try them by hand.

**Re-check event page** on the card does the same thing on demand (no 10-minute limit; one check per recording at a time), for when you can see a source is struggling before PVArr can. It only replaces a source that has failed since the last check, never a working one: when none has, the card log says how many working links it found and that nothing was replaced. Every re-check also logs the counts for the rest of the page (its own links are skipped), e.g. `other links on it: 9 links: 3 working from 1 real source (A ×3), 6 unresolved.`, so you can tell when the page simply has no other feed. A recording started from manually entered links only has no page to re-check, so the button does not appear.

A cookie that has expired since you pasted it (Cloudflare's last hours, not days) means the re-check falls back to FlareSolverr if you run it, or finds nothing; the card log says so. The cookie is kept in the session file under `/config` (readable only by PVArr's user) so a restart can carry on; it is never returned by the API. A re-checked link can occasionally be the wrong channel, as with **Find**: it is only used once the current source dies, and the card says when a slot was swapped.

### A source whose page names another game

An event page can list a link that plays, but plays a different game. Each
time PVArr connects to a source, and on the 90-second check of the backups, it
compares the title of the link's page with **Team A** and **Team B**:

- The title names either team (a word of its name, city or nickname, or its
  abbreviation in capitals): fine, nothing is shown.
- The title names a game ("A vs B", "A @ B", or a full team name from the
  offline team list) and neither of your teams: the source gets an amber
  **other game?** on the card (hover for the title), one line in the card log
  and, when it is the stream being recorded, one notification per recording.
- Anything else ("Player", a site name, no title): no opinion, nothing changes.

It is a warning only. PVArr keeps recording and keeps the failover order,
because a page title is the page's own claim and can be generic or out of
date; **Wrong game** on the card is still how you tell it to leave a feed for
good. The check is lenient: a title that shares a city with one of your teams
passes, and sports the team list does not cover are judged on "vs" alone.
Titles are shown with their numerals removed (digits of any script,
superscripts, Roman-numeral and circled characters, date signs) and the
notification carries no page text, so a score in a title cannot reach you.
The check is off when the teams are left at the form's defaults, and it has
nothing to compare for a link that is a bare playlist URL or one resolved by
yt-dlp (no page title). A title that only reads like a game ("Live: City @
home") can be flagged too; that is the price of a check that needs no site
list. After a restart resumes the recording the notification can come once
more.

### Reading the game from the page

**Read game** (next to Find) fetches the page once, checks no links, and
fills in the form from what the page says about the game:

- **Sport, Team A, Team B.** Read from schema.org event data when the page
  has it, otherwise from an "A vs B" heading, description or title. Names
  are matched against the offline team list, so they come out spelt the
  same way every time and the league is filled in (a hockey page with two
  NHL teams gives `NHL`). A team the list does not know keeps the page's
  spelling, and the sport is whatever label the page gives (for example a
  foreign soccer league).
- **Start at / End at.** From a machine-readable start time on the page (a
  `data-timestamp`-style Unix time, `<time datetime>`, or the event data).
  End at is the start plus a usual game length for the league (NFL 3.5 h,
  NHL 3 h, NBA 2.75 h, soccer 2.25 h, 3 h otherwise). A game already marked
  LIVE records from now. With a future start the button turns into
  **Schedule**.
- **A listing page** (one page linking to many games) shows those games
  instead, live ones first, then by start time. Click one: its own page
  becomes the event page and the form is filled in from the listing.

Everything filled in stays editable, and anything the page does not say is
left as it was. **Find 3 streams** also fills in Sport and the teams from the
page it checks (not the times). Nothing here is site-specific: pages without
these details simply fill in nothing. Read game counts as an event-page
check for the one-at-a-time rule below.

### The Events tab: schedule several games from a listing page

**Events** (header button, or the tab) keeps the listing pages you use often,
so you do not paste them again. **+ Add page** saves one (a link and an
optional name; up to 20, kept in `/config/event-lists.json`, no cookie).
Click a saved page to list its games, grouped **Live now**, then by day, with
the local start time, league and usual length. Tick games and press
**Schedule selected**; each becomes an ordinary schedule:

- **Start** is the page's start time minus the lead you choose (5, 10 or
  15 min early); a game already under way starts now.
- **End** is the start time plus the league's usual length (as above),
  plus the margin you choose (**Keep 0, 15, 30 or 60 min after**) for games
  that run long. A recording already running can be extended from its card.
- A game already scheduled shows **Scheduled**; one with no time listed,
  or long over, cannot be ticked. **Edit** opens the New Recording form
  filled in from that game, for anything else.

Each game gets its own result beside it, and the 20-waiting-schedules limit
is checked before anything is sent. When three or more ticked games start
within 10 minutes of each other the tab says so: their event pages are
checked one at a time (up to about a minute each), so the last one starts
later than the first, and a longer lead covers that. Listing a page is an
event-page check too, so doing it right at a kick-off delays that game's
check by up to a minute. A listing page on the internet cannot list a game
whose link points into your local network; such links are left out.

A game is read from a link's title, from two known team names side by side, or
from the link's own text ("A vs B"). In that last case the link must also carry
a start time, or both names must be teams PVArr knows, so an article that says
"vs" is not taken for a game. Short names ("Wisconsin") count when the link
also names the league and only one team in it is called that.

### Following a team

Under the saved pages, **Followed teams** keeps a list of teams (pick the
league, then the team from the suggestions; up to 30, kept in
`/config/follows.json`, so `/config` must be writable: the panel says so when
it is not). While at least one team is followed, PVArr reads the saved pages
30 minutes after each read finishes (and straight away when you follow a team
or save a page; the first read after a restart waits 10 minutes), the same
read as clicking a page, and schedules each listed game of a followed team:

- the league must match (a school's football team is not its hockey team),
  and the game must start within the next 48 hours. When the page gives no
  start time, or does not say which sport two schools are playing, PVArr takes
  both from ESPN's public schedule. A game without a start time on the page is
  left alone when that schedule does not have it, has it called off, or has no
  set time for it yet;
- **Start** is 5 minutes before the listed time; a game already under way
  (after a restart, say) starts at once and records the rest. **End** is the
  league's usual length plus **Followed games: keep after** (Settings tab,
  30 minutes by default);
- a team plays one game at a time: if it already has a schedule whose window
  overlaps (made by you or by an earlier read), or was scheduled for a game
  within 12 hours of this one, the game is left alone. So a page that moves a
  game's time, two pages that list it differently, or a page that lists a team
  against many opponents still make one schedule, and a schedule you cancel
  stays cancelled (the cost: the second game of a doubleheader is yours to
  schedule). Unfollowing a team leaves its schedules in place;
- an opponent the team list does not know keeps only the letters of the page's
  spelling (at most 60), so no page text such as a link or a score reaches a
  file name or a notification.

Each one shows **followed** in the schedule list, and each read that schedules
something sends one notification listing the games. At most 15 followed
schedules wait at once, leaving the rest of the 20 for yours; a game that
does not fit is tried again on a later read.

A saved page that cannot be read two times in a row sends one notification
naming the page (then none until it has been read again, or PVArr restarts):
games listed only there are not scheduled meanwhile. Saving a second page that
lists the same leagues covers for the first. The panel's **Last check** line
also counts unreadable pages.

Reading pages costs what clicking them costs: a plain page is a second or two,
one behind a FlareSolverr check up to a few minutes, and while a page is read a
**Find** or another page check waits (it says why). So the reads stay out of
the way:

- no page is read while a recording runs (the panel says it is waiting; it
  looks again every 5 minutes), since a read takes CPU and bandwidth from the
  recording and holds the lock its source re-check needs;
- a page is left for the next read when an event-page check is running or a
  schedule's check is due within 10 minutes;
- one read stops starting pages after 10 minutes and the next carries on from
  where it stopped, so keep the saved pages few;
- a page that cannot be read is logged once per new reason, not every read.

A game's link came from a public page; if at its start it resolves to an
address in your local network, the schedule fails rather than fetch it.

## Scheduling a recording

Fill in the form as usual with an event page, then set **Start at** and
**End at** (both in your browser's local time; PVArr stores them as absolute
timestamps, so the container's timezone does not matter). With a Start at in
the future the button reads **Schedule**, and the job appears under
**Scheduled** on the Live Recorders tab with a **Cancel** button.

At the start time PVArr:

1. checks the event page exactly as **Find 3 streams** would;
2. builds the candidate list from the first three working links, topping up
   any spare slots with links you entered manually (no duplicates). If the
   page yields nothing, the manual links alone are used;
3. starts an ordinary recording through the same path as the Start button,
   ending at **End at**, and sends the usual "recording started"
   notification.

Jobs due at the same time start together: each runs on its own, so a job
with only manual links never waits behind another job's page check. Page
checks themselves still run one at a time.

A job whose page yields nothing but which has manual links starts at once on
the manual links and does not recheck the page later. That is deliberate: it
protects kick-off, and failover between the manual links works as usual.

If there is still nothing to record (the page has no links yet, none of them
play, or the page answers with an anti-bot check), the job stays waiting and tries again
**every 2 minutes, then every 5 minutes after five misses, until End at**.
You get one notification on the first miss and one more if the window closes
with nothing recorded. If the start itself is refused (for example the disk
is below `PVARR_MIN_FREE_GB`), the job is marked failed and is **not**
retried, since it would hit the same wall; you are notified. If PVArr is
shutting down when a job comes due, the job is left waiting and runs after
the restart.

While it retries, the job's badge says why instead of plain *waiting*:
**not listed yet** (amber: the page has no links yet, normal before
kick-off), **blocked** (red: an anti-bot check), **page error** (red: the
page would not load) or **no stream** (red: links found, none play). Under it, PVArr lists up to five links that failed in a way
you can fix by hand, each with what to do: a player that builds its link in
JavaScript (copy the `.m3u8` from DevTools), a host that wants a cookie or
referer, or a rejected token (open the page for a fresh link). **Record
manually** opens New Recording with the game, its page, its end time and that
link filled in. Links that are dead, not video, blocked by your DNS or refused
by a host that refuses everything are not listed. These links appear on the
dashboard only, never in a notification.

**Low disk.** A waiting job shows an amber **low disk** line when the volume
looks too small for it: its length at an assumed 6 Mbit/s (about 2.7 GB an
hour; nothing is known about the stream before it is found), plus the same
for every scheduled recording that starts before it and the time left on
recordings already running there (at their measured rate), plus
`PVARR_MIN_FREE_GB`, against the free space right now. It is read afresh on
every refresh, so it clears as soon as you make room. From 20 minutes before
the start you get one notification per job if the warning still holds. It is
a warning only: nothing is deleted, and the job starts as scheduled (and
stops at the floor if the space does run out). Rebroadcast-only jobs write no
recording and never warn.

The estimate has limits. It assumes earlier recordings are still on the
volume when this one runs (moving them off in between makes it pessimistic).
Folders count as one volume when the system reports one device for them, so
btrfs subvolumes or a pooled mount (mergerfs) that share space are costed
apart and can under-warn. A volume that does not answer within 2 seconds (a
network mount that has gone away) shows no warning at all rather than
holding up the list; the container log says so once.

Why the page is checked at the start time and not when you schedule: stream
links carry tokens that expire within hours, and most links on an event page
only appear shortly before kick-off. The page address is the stable part.

**A pasted browser cookie can expire before the start time.** A pasted
`cf_clearance` cookie lasts as long as the site's owner configured: Cloudflare's
default is 30 minutes, some sites allow hours or days. So a cookie pasted in
the afternoon for an evening game will often be dead by kick-off, and PVArr
cannot tell in advance. If it has expired when the job runs, the check is
challenged: the job says so in its message (*"answered with a Cloudflare
check"*), keeps retrying, and notifies you once. To fix
it, cancel the job and schedule it again with a fresh cookie, or, better,
run [FlareSolverr](flaresolverr.md), which loads the page afresh on every
check and does not depend on a cookie's lifetime. A schedule close to its
start time with a freshly pasted cookie is the reliable case.

Restarts: schedules are kept in `/config/schedules.json` (readable only by
PVArr's user, because it can hold that cookie). If PVArr is down at the start
time but back before End at, the job starts late; if the whole window passes,
it is marked missed. A job leaves the list as soon as its recording starts
(the recording's own card takes over, so **Cancel** never applies to a running
recording; stop it from its card). Failed and missed jobs stay listed for a
day so you can read why, and their cookie is dropped from disk as soon as they
finish. At most 20 jobs can be waiting at once (`429` beyond
that). If `/config` is not writable the job still runs, but the dashboard
warns that it will not survive a restart. Recurring schedules are not supported — for a weekly
slot, use cron with `curl` against `/api/schedules` or `/api/recordings/start`.
