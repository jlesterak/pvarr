# PVArr — a self-hosted DVR for live HLS streams

> **🤖 Built by AI.** Anthropic's Claude designs, writes, tests and reviews PVArr, from a first architecture by Google's Gemini; a human decides and reviews. See [AI Genesis & Environmental Footprint](#ai-genesis--environmental-footprint).

Pronounced *peevee-ARRRR*, like a pirate, matey.

PVArr records live HLS streams (the "playlist of short video chunks" format most web video uses) to one clean file. Give it up to three links to the same event and it records the whole thing, switching to a backup automatically when a source dies or freezes, and keeping one continuous timeline across the switch. While it records, the stream shows up in Plex, Jellyfin or Emby as a live channel. No database, no accounts, no cloud.

![The PVArr dashboard recording a synthetic test stream, after a switch to its backup](docs/screenshot.png)

**What it does**

- **Failover that keeps going.** A primary plus two backups; on a stall, a crash or a silent freeze it moves to the next source, and cycles back round rather than giving up while the event is still on.
- **One file, one timeline.** Every switch is appended to the same recording with its clock continued, so the file plays and seeks correctly even while it is still being written. Finished recordings are remuxed to MP4 (no transcode).
- **Paste and record.** Paste a stream URL or the page that plays it; PVArr finds the playlist, works out the headers it needs, and checks a real segment downloads before you start.
- **Set it and walk away.** One-shot schedules with a start and end time; recordings survive container restarts and stop cleanly at their end time.
- **Live TV in your media server.** A virtual HDHomeRun / M3U tuner with a guide that says which source is feeding each recording.
- **Optional extras.** Commercial chapter marks via comskip and a break-card pass for sources that swap ads for a card. The card pass comes with `PVARR_COMSKIP=1`, needs only FFmpeg (so it runs even without comskip), costs a few minutes of one core per game, and marks a stretch only when its pictures recur from an earlier or later break. Marking that a restart interrupts is run again at the next start. Detection runs one recording at a time, at low CPU priority (`nice`), and at idle disk priority where the host's disk scheduler supports it (`ionice` idle class: BFQ only; `mq-deadline` and `none` ignore it), so two finishing recordings never run two full-file passes beside one still capturing; the remux writes to a `.part` file and renames it when done, so an interrupted remux never leaves a half-written `.mp4` under the recording's name. An **Ad Stats** tab shows how much of each recording was ads. Also: notifications via Apprise (ntfy, Gotify, Discord, Telegram, email and 100+ more), offline league/team autocomplete for tidy filenames.

---

## Scope

What you record is your responsibility.

- **No DRM, ever.** PVArr does not decrypt Widevine, FairPlay or PlayReady. Pages that need a login use your own browser session.
- **No decrypting a player's playlists.** PVArr records playlists a browser can fetch as they are; a player that decrypts its playlist inside the page is not supported.
- **No site-specific code or stream lists.** Requests for either are closed. Don't post stream URLs in issues; **Copy trace** on the dashboard strips tokens for you.

Streams are HLS. Packagings seen on event pages are read as well: segments packed inside PNG or WebP images and playlists delivered as JSON segment lists ([details](docs/finding-streams.md)). Those pass the video through PVArr itself: an FFmpeg image decode per PNG segment (about 0.1 s on a desktop, several times that on a Raspberry Pi; WebP needs none) and a few Mbps on loopback. A playlist whose token lasts only seconds and which hands out the next one on every reload is followed through the same relay, playlist only: the video still goes straight to FFmpeg.

PVArr sends no telemetry and contacts nothing except the URLs you give it and ESPN's public API. From that it reads a day's schedule for a league, to recognise the game being recorded and to find the start time of a followed team's game that a page lists without one. The request names the league and the date, not your teams.

---

## Quick start

**Requirements:** Docker with Compose, on **Linux amd64** (x86-64). The image is amd64 only and about **1.1 GB** on disk; there is no ARM build for a Raspberry Pi or ARM NAS yet.

1. Save [`docker-compose.yml`](docker-compose.yml) in an empty folder, and next to it a `.env` with your user, group and timezone:

   ```bash
   cat > .env <<EOF
   PUID=$(id -u)
   PGID=$(id -g)
   TZ=America/Denver
   EOF
   ```

   `TZ` matters: recordings are named by date, and without it the container runs on UTC, so an evening recording gets tomorrow's date.

2. Start it:

   ```bash
   docker compose up -d
   ```

3. Open <http://localhost:8999>. Recordings land in `./recordings`; session state in `./config`.

To build from source, pin a version, or run without Docker, see [Installation and configuration](docs/installation.md).

> **Keep it on your LAN.** PVArr has no login. Anything that can reach port 8999 can start, stop and delete recordings. Do not port-forward it; put it behind a reverse proxy with authentication if it must leave your network.

## Your first recording

1. Press **Add Recording**.
2. Fill in **Sport**, **Team A** and **Team B** (they name the file, e.g. `2026-10-08_NCAAF_Montana_State_Bobcats_vs_Montana_Grizzlies_720p.mp4`; anything works, autocomplete is just a convenience).
3. Open **Enter stream links manually** and paste the stream into **Primary**. Paste the **page that plays the stream** rather than an `.m3u8` copied from DevTools when you can: PVArr re-resolves a page every time it connects, so a token that expires mid-event is renewed instead of replayed. A green line under the field means the probe found a playlist and a segment downloads.
4. Add **Backup 1** and **Backup 2** if you have them. A backup from a *different* source is worth more than a second link to the same one.
5. Optionally set **Stop After (min)**, then press **Start Recording Session**.

The card shows which source is live, how much has been captured, any segments the source failed to deliver, and the **time without data**: every gap of more than 12 s in which the file got nothing new (freezes, failovers, reconnects), so a recording that keeps freezing shows as short even when no segment was reported lost. The finish notification repeats it when it reaches a minute. Each time PVArr leaves a source that stalled for 8 s or more, the log lists those stall lengths, and the last lines of a recording sum them up per source (measurement only; the freeze timer is unchanged). Click a source to switch to it, or **Force Failover** to move on. If a stream turns out to be the wrong game, **Wrong Game** leaves it and never uses that stream again in this recording, even behind a different link: mirrors of the same feed are skipped too, and the event-page re-check will not swap it back in. The re-check also does not count links playing a marked stream as found, so it keeps looking (the browser sidecar included) for a stream that is not marked; when every source of the recording is marked, it looks as widely as with nothing recording (up to 12 pages, two at a time). Marked sources show "wrong game" on their badge, and the mark survives a restart. PVArr also catches one kind of wrong game on its own: when a backup's playlist sits on the same provider host and path as the stream already recorded but carries a different event number in that path (`/hls/event-123456/` against `/hls/event-123457/`; dates and timestamps in a path never count), it is skipped and marked wrong game, the backup check avoids it, and the event-page re-check will not swap it in. The first stream that delivers data sets the number; marking that stream Wrong Game clears it. This automatic mark is not kept across a restart (the first stream to deliver after it sets the number again). A link can also relay a whole channel that is showing something else while the game airs elsewhere. For that, PVArr reads the **score bug**: every 2 minutes it decodes one frame from the end of the recording's own file and reads the top and bottom of the picture with Tesseract, letters only (digits are never read, so the score and the clock never reach PVArr), looking for either team's code or name. When a source has shown neither for 20 minutes, the log and a notification say so once (a long pre-game show can trigger it too). **Hockey only**, PVArr also acts on it: while the source being recorded has not shown the teams it is read every 30 s for its first 20 minutes, and after 2 minutes each 90 s backup check also reads the score bug on one recent segment of one backup, in turn (one segment download and a few seconds of CPU per round). When the source being recorded has gone 8 minutes (and 8 reads) without the teams and a backup that is answering showed them in the last 10 minutes, PVArr switches to that backup, logs it and sends a notification; a few seconds are lost at the switch, as with any failover. It is a plain switch, not a Wrong Game mark (a channel that aired something else before the game often carries it later), and it happens at most twice per recording. A failover also prefers a backup that has shown the teams. A pre-game show on every source switches nothing: the move needs a backup that shows the teams. Other sports keep the warning only until their score bugs are calibrated. A source that has shown the teams once is not checked again, so ads and intermissions never trigger it. Each read costs a few seconds of one CPU core, under `nice`. The check is off when Tesseract is missing, when either team is not in the team list, and for rebroadcast channels. PVArr also remembers the Referer each feed last delivered video with: if a later connect to that feed (a failover back, or a fresh link from the event page) finds no Referer of its own, it reuses that one rather than starting without, since a host can start asking for one mid-recording while its playlist still answers without. The card also counts **real sources** (links that are mirrors of one feed count once, and the count turns amber when every backup is the same feed), shows the **stream rate** the recording needs from your connection, and puts a dot on each backup from a light check every 90 s (green answers, red does not; failover skips a red one while any other is left, and a red one is re-checked every 3 minutes). If three or more segments go missing within five minutes, PVArr sends a notification (at most one every 15 minutes) naming the rate the stream needs. **Slow connection:** PVArr records the best quality it can, and drops to a lighter stream only when your connection, not the source, is losing segments (segments that time out or expire before they arrive; a source error such as a 404 never counts). Four such losses within five minutes trigger the step: first to a lower quality of the same stream when its playlist offers one, otherwise to a backup that is a different feed and at most three quarters of the current bitrate. Each step costs a few seconds of video, like a failover. After 20 quiet minutes it goes back to the best quality; if losses come back within 10 minutes of that, it stays on the lighter stream for the rest of the recording (at most three step-downs per recording). With nothing lighter available it says so once and keeps recording. The file can then change resolution partway through, as it already can after a failover. When the recording stops it is remuxed to `.mp4` and appears in the **Library** tab. If the probe goes red, [Finding the stream URL](docs/finding-streams.md) explains what each result means.

If you have a page that links to several sources for the same event, paste it into **Event page** and press **Find 3 streams**: PVArr checks the links on it, measures the ones that play (resolution, bitrate, how fast they arrive, how blocky the picture is) and fills the three slots with the best three. To prefer a broadcast, list words from its row on the event page in `PVARR_PREFERRED_CHANNELS` (e.g. `network a, home feed`): a matching stream goes first whenever it keeps up and measures at least 720p (`PVARR_PREFERRED_MIN_HEIGHT`; a lower one is ranked like any other), and the Find list shows each link's row text so you can see what to match. A channel name says which network, not which game: a network can air another sport before, after or instead of yours. So when the recording names a league and both teams, PVArr looks the game up in the public schedule it already uses for team names (one request when the scan or recording starts), and a stream whose playlist path carries that game's id outranks every preferred channel among streams that keep up (`[game id]` in the picks log). During the recording, failover goes to such a stream first, and a recording on any other source moves to one that is answering once that source has run 2 minutes without showing the teams in the last 10 (at most 4 times per recording, a few seconds lost each time). This is how a step down to a weak backup gets back up, too. The id is a strong hint, not proof: a channel relay can name its playlist after the game and air something else, so the score-bug check below reads these streams too, and one that goes 20 minutes without showing the teams loses that preference until the teams appear on it. After such a stream freezes, PVArr waits 10 minutes before moving back to it. Many streams carry no such id; for those the score-bug check below is the only content check. The result says how many *real* sources the links come down to (e.g. "12 links: 4 working from 2 real sources (A ×3, B ×1), 2 not video, 6 unresolved"): mirrors of one feed share a letter, and a link whose segments are not video is never picked. The recording card shows the same for its candidates ("2 real sources", a letter on each badge). **Read game** fills in the teams, league and start/end times from that page instead, or lists the games on a page that links to many, to pick one and schedule it. For pages like that you use often, the **Events** tab keeps them: pick a page, tick the games you want and schedule them all at once. **Follow a team** there and PVArr reads those pages every 30 minutes (never while recording) and schedules that team's games itself, 5 min early with 30 min kept after by default, one schedule per game ([Following a team](docs/event-pages.md#following-a-team)). See [Event pages](docs/event-pages.md).

**Settings tab:** the free-space floor, the longest recording without an end, resume limits, the time kept after a followed game, preferred channels and their lowest resolution, stream ranking, page timeouts and commercial detection can be changed on the dashboard, without a restart. A value saved there wins over `.env`; **Reset** goes back to it. Paths, ports and notification links stay in `.env` ([list](docs/installation.md#environment-variables)).

## Scheduling

Set **Start at** and **End at** on the same form; the button changes to **Schedule**. At the start time PVArr checks the event page (if you gave one), takes the best three working streams (measured as for Find), tops up with any links you entered manually, and records until the end time. The container log notes which streams it picked and what each measured (as it does for **Find 3 streams**). If nothing plays yet it retries every few minutes until the window closes and notifies you; meanwhile the job shows **no stream**, **blocked**, **page error** or **not listed yet** instead of *waiting*, and lists any links a manual step could fix (with a **Record manually** button). If a recording's sources die partway through, PVArr re-checks the event page for fresh links (see [When sources die mid-recording](docs/event-pages.md#when-sources-die-mid-recording)). While recording, a source whose page title names a different game than the two teams you entered is marked **other game?** on the card (and you are notified once); it is a warning only, and **Wrong game** stays your decision. A waiting job shows an amber **low disk** line when the recording volume looks too small for it and the recordings before it, and you get one notification 20 minutes before the start if it still does; nothing is deleted and the job starts anyway (see [Scheduling a recording](docs/event-pages.md#scheduling-a-recording)). Schedules survive a restart, and a job leaves the list as soon as its recording starts (the recording's own card takes over). A running recording's card has **+15m**, **+30m** and **+1h** buttons to keep recording past its end (for overtime), and **Edit** to set an exact end time. One-shot only, apart from followed teams (above); for anything else recurring, use cron with `curl` against the API. Details: [Event pages and scheduling](docs/event-pages.md#scheduling-a-recording).

## Organising finished recordings

Set `PVARR_LIBRARY_DIR` and each finished recording is moved, after it is remuxed, into a tree Plex reads as a show per sport:

```
/recordings/Sports/NFL/Season 2026/NFL - S2026E07 - Bears vs Packers.mp4
```

The season is the calendar year of the recording. The episode number is the highest one already in that season folder plus one, so a file you move or delete by hand never makes the next number wrong. Recording itself is unchanged (flat files in `recordings/`); if the move fails the file simply stays there and the recording's log says why. Unset, nothing changes. In Plex add `Sports` as a library of type **TV Shows** with the **Personal Media Shows** agent. Each file carries `<Team A> vs <Team B>` as its title tag, which that agent uses as the episode title. If the library was ever matched with an online agent, unmatch each sport's show and **Refresh Metadata** on it; an unmatched show keeps its old name, so edit that back to the folder name (NFL, NHL) once.

The easiest setup is a folder *inside* the recordings volume (`PVARR_LIBRARY_DIR=/recordings/Sports`), which PVArr creates itself. A library on a separate mount (a different `-v`) is refused, even on the same disk: a rename cannot cross mounts, and PVArr will not silently copy a multi-GB file. Mount one parent folder for both instead. Details: [Installation and configuration](docs/installation.md#environment-variables).

## Watching in Plex, Jellyfin or Emby

PVArr emulates an HDHomeRun tuner. In Plex: **Settings → Live TV & DVR → Set up Plex DVR**, enter `http://<pvarr-host>:8999` as the device address, and `http://<pvarr-host>:8999/live/epg.xml` as the XMLTV guide. Jellyfin and Emby use the M3U playlist at `/live/playlist.m3u`. Each running recording appears as a channel, so you can watch an event while it records. Details: [Plex, Jellyfin and Emby](docs/tuner.md).

---

## Documentation

| Page | What's in it |
|---|---|
| [Features in detail](docs/features.md) | Every feature, with the reasoning behind its defaults |
| [Installation and configuration](docs/installation.md) | Compose, building from source, pinning versions, requirements, every environment variable |
| [Finding the stream URL](docs/finding-streams.md) | How the probe works, what to paste, reading the probe trace, manual headers |
| [Event pages and scheduling](docs/event-pages.md) | Finding three working streams from one page, pages that need your browser session, schedules |
| [Browser sidecar](docs/browser-sidecar.md) | Optional container that resolves links whose player builds its playlist in JavaScript, and how to isolate it |
| [FlareSolverr](docs/flaresolverr.md) | Optional helper for event pages that need a real browser, and how to keep it off your LAN |
| [Plex, Jellyfin and Emby](docs/tuner.md) | Virtual tuner setup, what the guide shows, gaps at a failover |
| [Commercial detection](docs/comskip.md) | comskip chapters or cuts, tuning and scoring an ini |
| [HTTP API](docs/api.md) | Every endpoint, for scripts and cron |
| [Troubleshooting](docs/troubleshooting.md) | Common problems, fixes in earlier versions, measuring a host |
| [Development](docs/development.md) | Architecture, tests, refreshing the team list, releasing |

Support is best effort from a single maintainer. Bug reports are most useful with the PVArr version, how you installed it, your host's architecture, and the probe's **Copy trace** output.

---

## Credits

PVArr is mostly glue around other people's work:

- [FFmpeg](https://ffmpeg.org) does every byte of the recording and remuxing.
- [hls-restream-proxy](https://github.com/pcruz1905/hls-restream-proxy) by pcruz1905: the fallback proxy and header detection.
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) resolves pages to playlists; [curl_cffi](https://github.com/lexiforest/curl_cffi) gives the probe a browser-compatible TLS client.
- [Comskip](https://github.com/erikkaashoek/Comskip) finds the commercials; [Apprise](https://github.com/caronc/apprise) sends the notifications; [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) is the optional event-page helper.
- [FastAPI](https://github.com/fastapi/fastapi), [Uvicorn](https://github.com/encode/uvicorn), [Jinja](https://github.com/pallets/jinja) and [Requests](https://github.com/psf/requests) run the server; [Alpine.js](https://github.com/alpinejs/alpine), [Tailwind CSS](https://tailwindcss.com), Inter and JetBrains Mono make the dashboard.
- The *arr projects, whose conventions PVArr borrows, and SiliconDust's HDHomeRun, whose protocol lets Plex, Jellyfin and Emby see PVArr as a tuner.

---

## License

[The Unlicense](LICENSE) — public domain. Do whatever you want with it; no attribution required.

---

## AI Genesis & Environmental Footprint

Machines wrote this. Gemini drew the first architecture; Claude has written the code, tests and audits since; a human points, decides and reviews.

Those models were trained on a huge pile of other people's work, unasked and unpaid. That debt has no payment address. The Luddites didn't hate machines; they broke the ones being used to break them. The question is still whose hands are on the machine, and who eats.

**Footprint: unknown.** Nobody metered this build, and the companies that could say what a token costs in watts and water don't publish it. Distrust any precise CO₂ figure, including one this README could have made up.

**Offsets don't un-burn anything.** If you want to give anyway, give somewhere structural: [Cool Earth](https://www.coolearth.org) pays forest communities to keep their land, and [Wren](https://www.wren.co) costs less a month than the DVR subscription you just cancelled.

The point isn't the donate button. You now own a video recorder: no subscription, no account, nothing phoning home, nobody who can switch it off. ***Go do it again somewhere else.***

---

**Maintainer:** jlester.ak
**License:** [The Unlicense](LICENSE) — public domain
