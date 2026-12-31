# Changelog

All notable changes to PVArr are listed here, in [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) style. Earlier history is summarised in the README and TODO.

## [Unreleased]

### Added
- A followed team's game that a page lists without a start time, or without saying which sport, is scheduled at the time and in the league ESPN's public schedule gives. Requests name the league and date only.
- One notification when a saved list page cannot be read two times in a row, since followed games listed only there are not scheduled.

### Fixed
- A listing page that names its games in the link text ("A vs B"), or gives start times in `data-ts`, now lists them; it used to answer "No teams or games found". Short school names count when the link names the league.
- College games are looked up in the full Division I and FBS schedule. Only the ranked and featured games were read before, so most college games never got the game id that picks the right stream.
- A listed college game whose link (address, title or text) says women's is no longer listed as the men's game of the same schools.

## [0.24.2] - 2026-12-18

### Fixed
- A playlist path carrying the scheduled game's id no longer turns the score-bug check off; a source that goes 20 min without showing the teams loses the id's preference until they appear.
- No switch back to an id-carrying backup within 10 min of its freeze.
- Browser sidecar: a dead Playwright driver is restarted on the next request instead of failing every resolve until a manual restart.

### Changed
- Browser sidecar drops page console output before it reaches the driver, and reports when a page sends the browser to its home page.

## [0.24.1] - 2026-12-14

### Fixed
- Release build: a time-zone-dependent test failed on the UTC build runner, so no 0.24.0 image was published. 0.24.1 is 0.24.0 with that test fixed.

## [0.24.0] - 2026-12-14

### Added
- The scheduled game's id is looked up in the public schedule PVArr uses for team names (league and both teams known). A stream whose playlist path carries it ranks above every preferred channel among streams that keep up, failover goes to it first, and a recording on any other source moves to an answering one after 2 min without a fresh sight of the teams (at most 4 times per recording). This is also the way back up from a weak backup.
- Hockey: an unconfirmed source is read every 30 s for its first 20 min, each standby round reads the score bug on one backup's segment in turn, and after 8 min without the teams the recording switches to a backup that showed them in the last 10 min (at most 2 per recording). Failover prefers a backup that showed the teams.

### Changed
- Score-bug sightings go stale after 10 min where a switch can use them (hockey, or a known game id): a confirmed source is read again every 2 min, since a channel can move on to other programmes.

## [0.23.0] - 2026-12-12

### Added
- Follow a team (Events tab, `config/follows.json`): the saved list pages are read every 30 min, never while recording, and each listed game of a followed team within 48 h gets an ordinary schedule, 5 min early to the league's usual length plus `PVARR_FOLLOW_KEEP_MIN` (30, Settings tab). One schedule per game; at most 15 followed schedules wait.
- `PVARR_PREFERRED_MIN_HEIGHT` (default 720, 0 = any, Settings tab): a preferred channel measured below it is ranked like any other stream.

### Fixed
- Score-bug check reads each strip plain, inverted and thresholded; light-on-dark team codes were missed and gave a false "teams not on screen" warning.

## [0.22.0] - 2026-11-28

### Added
- Score-bug check: every 2 min one frame of the recording is read with Tesseract, letters only (no score or clock), for either team's code or name. A source showing neither for 20 min gets one warning line and one notification; nothing is switched. A source seen once is not checked again. Off without Tesseract, for unknown teams and rebroadcasts. The image adds `tesseract-ocr`.

## [0.21.0] - 2026-11-28

### Added
- Stream ranking checks the picture: 1.5 s of each working stream is decoded (FFmpeg `blockdetect`, one thread under `nice`) and a stream more than 20% blockier than the cleanest is ranked after the clean ones, ahead of resolution. A far-cleaner outlier (a static card) is not the yardstick; the check is skipped when the ranking budget runs short.
- `PVARR_PREFERRED_CHANNELS`: whole-word keywords matched against each link's event-page row and URL; a match is probed first, never cut by the link cap, and ranked above every other stream that keeps up. The Find list and the picks log show each link's row text.
- Settings tab and `GET/PUT /api/settings`, `DELETE /api/settings/{key}`: 11 settings changeable without a restart, saved in `/config/settings.json`, winning over the environment.

### Security
- ffprobe opens segment formats only; a playlist posing as a segment can no longer point it at local files. The picture check forces MPEG-TS.
- The `<base>` and `<a href>` patterns on event pages are bounded; a padded page with unclosed tags took minutes to parse.

## [0.20.3] - 2026-11-22

### Fixed
- The dashboard no longer says "System Idle" while a finished recording is still being remuxed, moved to the library or scanned for commercials (FFmpeg/comskip can run for up to an hour after capture, or after a restart). The header shows "Processing N recording(s)" and the Live Recorders tab lists each one with its step and elapsed time; `/api/status` carries the same list as `post_processing`.

## [0.20.2] - 2026-11-19

### Fixed
- The event-page re-check of a running recording no longer counts links playing a stream marked as the wrong game as found, so the browser sidecar's look still runs for an unmarked one; the summary counts them ("N on the wrong game"). When every source of the recording is marked, the look is as wide as with nothing recording.
- The 90-second backup check leaves a backup that only the browser sidecar can open as unknown instead of "not answering", so failover no longer skips it.
- WebP-wrapped MPEG-TS segments with up to 16 pad bytes after the last packet are unwrapped instead of refused as images.

## [0.20.1] - 2026-11-13

### Fixed
- Commercial detection that a shutdown or crash cut short is run again at the next start, in the background. Before, a crash left the recording without chapter marks for good (the session was forgotten before the marking began), and a clean stop redid the marking only by accident, announcing the recording a second time. The recording is not remuxed, moved or announced a second time; after three unfinished runs it is left unmarked and the log says so. A run that is repeated does not add a second row to the ad statistics.
- A shutdown no longer waits (up to `PVARR_SHUTDOWN_TIMEOUT`) for a recording whose only remaining work is commercial detection, and no longer logs that its `.ts` was left un-remuxed when the finished file was already in place.
- An unfinished hidden chapter copy (`.<name>.chapters.<ext>`) left beside a recording by a killed run is removed before the marking is run again.

## [0.20.0] - 2026-11-12

### Added
- Browser sidecar, nothing recording: a scan looks at up to 12 unresolved links, two pages at a time, within 3 min (during a recording it stays at 4 links, one page, 45 s). A scheduled recording that already has a working link keeps the 45 s limit so its start is not held back; the look drops to one page once a recording starts; a link the sidecar was too busy for is asked again; a page gets no more time than the look has left.
- Team-name check (warning only): at connect and on the backup check, a link's page title is compared with the teams the recording was named for. A title that names another game ("A vs B", or full team names from the bundled table) and neither of yours puts an amber **other game?** on that source (`other_game` on the candidate in the API), one line in the card log and, for the stream being recorded, one notification per recording. Nothing is skipped or stopped; **Wrong game** remains your call. Shown titles have their numerals removed (any script, superscripts, Roman-numeral and circled characters, date signs), and `POST /api/probe` does not return the title. A backup already marked by the 90-second check notifies when the recording moves on to it. Off when the teams are left at the form's defaults.
- Low-disk warning for scheduled recordings: a waiting job shows an amber **low disk** line (and `disk_warning` in `GET`/`POST /api/schedules`) when its length at an assumed 6 Mbit/s, plus the scheduled recordings before it and the time left on running ones, plus `PVARR_MIN_FREE_GB`, exceeds the free space; one notification per job from 20 minutes before the start. Warning only: nothing is deleted or refused. The disk is read off the request path: a volume that does not answer within 2 s shows no warning and holds up neither the list, the scheduler nor a container stop.
- The browser's results are remembered per link host in `browser-hosts.json` (config folder), and the likeliest hosts are asked first; hosts that keep missing go last. A miss caused by a DNS blocklist does not count against a host.

### Changed
- Browser sidecar: a request to a host its DNS server answers `0.0.0.0` for (a network-wide blocklist) is still refused, but a miss now says "blocked by DNS" and how many hosts, instead of "private addresses"; a page the sidecar refuses reports the reason on the card instead of "HTTP 400". docs/browser-sidecar.md explains giving the sidecar another DNS server.
- Notifications a recording raises (lost segments, other game, step-down) are sent on their own thread, so a slow notification service cannot delay a connect or a failover.
- At connect, a busy browser sidecar is asked once more after a few seconds instead of counting as a failed source.
- The Compose example in docs/browser-sidecar.md pins the sidecar image with `PVARR_TAG`, like PVArr itself (it was always `:latest`).

## [0.19.0] - 2026-11-09

### Added
- Time without data on the recording card, in the finish log line and in the finish notification (from one minute): every gap of more than 12 s in which the file got nothing new, across failovers, so a recording that keeps freezing no longer reads "0 lost".
- Stall measurement: an attempt that saw stalls of 8 s or more logs their lengths when PVArr leaves the source, and a recording ends with one line per source (count, median, longest). Measurement only; the freeze timer is unchanged.
- A backup whose playlist sits on the same provider host and path as the stream being recorded but carries a different event number is skipped and marked wrong game on its own. The backup check and the event-page re-check refuse it too. Dates and timestamps in a path never count as event numbers.
- The Referer a feed last delivered data with is remembered for the rest of the recording and reused when a later connect to the same feed finds none. A Referer the probe chose is never replaced.

## [0.18.0] - 2026-11-08

### Added
- Optional browser sidecar (`ghcr.io/jlesterak/pvarr-browser`, docs/browser-sidecar.md): a separate container that opens a page in headless Chromium and reports the playlist its player requested. With `PVARR_BROWSER_URL` set, PVArr sends it links whose page loads but holds no playlist: in Find, scheduled scans and the event-page re-check when the probe came up short (up to 4 links, one at a time, 45 s at most), and on connect. Every playlist it returns is checked by PVArr's own probe. Unset, nothing changes.
- `PVARR_BROWSER_TIMEOUT` (default 30 s, 10-60): what the sidecar may spend on one page.

## [0.17.0] - 2026-11-07

### Added
- Segments packed inside WebP images (a short WebP header followed by MPEG-TS) are recognised by the probe and unwrapped by the relay; no decode needed.
- The mid-recording event-page re-check logs the links that gave no playlist (up to 20) on the recording's card.

## [0.16.0] - 2026-11-07

### Added
- Step down on a slow connection: four segment losses within five minutes that are timeouts (not HTTP errors from the source) switch to a lower quality of the same playlist, or to an alive backup that is a different feed at no more than 75% of the bitrate. Back up after 20 quiet minutes; stays down after a relapse within 10 minutes; at most three step-downs per recording.

### Changed
- The break-card pass finds cards by repeated pictures (a keyframe matching one at least five minutes away, held for 45 s) instead of quiet audio plus a missing score overlay. One FFmpeg pass instead of two; adds numpy to the image (~70 MB).

## [0.15.1] - 2026-11-05

### Added
- The recording card counts the real sources behind its links (mirrors of one feed count once) and turns the count amber when every backup is the same feed.
- Backups are checked every 90 s while another source records (a page and playlist fetch, no video), with a green or red dot on each badge. Failover goes to the next backup that answered, and falls back to plain order if none did; a backup that did not answer is re-checked every 3 minutes.
- The card shows the stream rate (bandwidth the recording uses, over the last minute). Three or more lost segments within 5 minutes send one notification (at most every 15 minutes) naming that rate.

## [0.15.0] - 2026-11-05

### Added
- **Wrong Game** button on a running recording (`POST /api/recordings/{id}/failover` with `wrong_game=true`). It marks the stream being recorded as the wrong game: PVArr leaves it at once and never connects to it again in that recording, under any link that plays the same feed (mirrors on other edge hosts included). Marked sources count as failed, so the event-page re-check refills their slots but never swaps the same feed back in; the mark survives a restart. Allowed on a single-URL session, which then keeps retrying until its window closes.

## [0.14.2] - 2026-11-04

### Fixed
- A lap in which any candidate recorded data no longer counts as fruitless, so "No data from any candidate" and the giving-up path only follow laps that really got nothing.
- The "FFmpeg said" line on a freeze (and a candidate's `last_error`) shows only FFmpeg output from the last 60 s; with none, the newest line is shown with its age.
- The event-page re-check probes each fresh link before it replaces a failed source, so a link with nothing playable no longer pushes out one that was working.
- The chapter remux keeps the recording's file permissions and is skipped (with a warning) unless the volume has the file's size plus 5 GB free.
- At boot, stale sessions are finished in the background after the server is up, and a clean restart no longer spends a recording's resume allowance.

## [0.14.1] - 2026-11-02

### Fixed
- A player page passing a protocol-relative URL through base64 (`atob("Ly9...")`) was not resolved: only base64 starting with "http" was decoded.
- A college game read from an event page could get the wrong league when both schools play several sports: an unrecognised label ("NCAAB") let the first shared league (football) win. "NCAAB", "CBB" and "NCAA basketball" now name men's basketball, a league word in the page's URL counts as a hint, and a sport word ("Basketball") narrows the choice to that sport.

## [0.14.0] - 2026-11-02

### Added
- Segments packed inside PNG images (video carried as a gzip of MPEG-TS in the pixels) are recognised and recorded: the probe and quality check unwrap them, and the loopback relay hands FFmpeg the MPEG-TS, fetching new segments as soon as the playlist lists them. The image is decoded by the bundled FFmpeg.
- Playlists delivered as a JSON segment list (`segments` with `url` and `duration`) are found next to an `.m3u8` in a player page and served to FFmpeg as m3u8 by the relay.
- A page that answers 401/403 to the probe's ordinary client is fetched again with the browser TLS profile, and its embeds are walked with it.
- When a player lists several playlists, the probe keeps the first whose segment check passes rather than the first that loads.
- `/api/probe` and `/api/status` add `wrapped` / `png_wrapped` and `json_playlist`.

### Fixed
- The single-URL probe could call a stream whose segments are plain images "resolved"; it now fails with "segments are images, not video".
- Mirrors whose playlist URLs differ only by a long token in the path now share a source letter.
- The relay refuses non-http(s) URIs and keeps serving the last good playlist through a brief 5xx/timeout instead of ending FFmpeg's run.

## [0.13.0] - 2026-11-01

### Added
- Extend or edit a running recording's end: **+15m / +30m / +1h / Edit** on the card, `POST /api/recordings/{id}/end` (`add_minutes` from the current end, or an exact `end_time`). Saved, so a resume keeps it.
- Events tab: **Keep 0/15/30/60 min after**, added to each scheduled game's end.
- A schedule that found no stream shows **not listed yet**, **blocked**, **page error** or **no stream** instead of *waiting*, and lists up to five links a manual step could rescue, with a hint and **Record manually**. `/api/schedules` adds `miss_kind` and `fixable`; `/api/aggregate` adds `fixable` per link.

## [0.12.0] - 2026-10-28

### Added
- Event-page checks count every link by status (working, not video, failed, unresolved, not checked) and group working links into real sources: mirrors of one feed share a letter. Shown in the result line, the link list, the re-check log and `/api/aggregate` (`summary`; `status` and `source` per link).
- The recording card shows how many real sources stand behind its candidates and a source letter on each; `/api/status` adds `source` per candidate and `distinct_sources`/`unknown_sources` per session.

### Fixed
- A link whose segments are not video (images, HTML) counted as working and could be picked as the primary; it is now excluded and listed as *not video*.
- Quality measurement ignored EXT-X-BYTERANGE and fetched whole files, so sources packing segments inside a non-video file were picked unmeasured; it now requests the range.

## [0.11.2] - 2026-10-26

### Changed
- New theme: warm wood, parchment and brass instead of blue (status colours keep their meanings).

### Fixed
- Plex showed every organised recording as "Episode 1" (or a date) when the Sports library uses the **Personal Media Shows** agent, which takes episode titles only from the file's title tag, never the filename. The remux now writes `<Team A> vs <Team B>` as the title tag, and writing comskip chapters keeps the file's tags instead of replacing them with an empty set.
- A source whose host this network's DNS blocklist answers with `0.0.0.0` / `::` (Pi-hole, AdGuard and similar) is now recognised as **blocked by DNS** rather than reported as a private address. The recorder fails over immediately, without the yt-dlp, header-detection and proxy retries that would ask the same blocked host, counts it as dead so the event page is re-checked for another source right away (one such source is enough; ordinary failures still wait for two), and a Find or re-check skips such links with the reason shown. Connecting to `0.0.0.0` reaches this very machine, so a blocked host is never tried.
- The fallback proxy's new segment-host learning (0.11.1) refused only private IP *literals*; `localhost`, alternate spellings such as `127.1` or `2130706433`, and LAN hostnames were still learned. It now resolves each host and learns it only when every address is public.

## [0.11.1] - 2026-10-25

### Added
- **Organise finished recordings** (`PVARR_LIBRARY_DIR`, off by default): after the remux a recording moves to `<dir>/<Sport>/Season <year>/<Sport> - S<year>E<NN> - <A> vs <B>.mp4`, a layout Plex reads as a show per sport. The episode number is found by scanning the season folder, so hand edits cannot desync it. A library on a separate mount is refused rather than copied; a failed move leaves the file in `recordings/` with the reason in the recording's log. The library listing now covers both folders and each row carries its folder.

### Fixed
- A live stream whose playlist serves MPEG-TS segments under a non-video extension (`.image` URLs with byte ranges) was refused in direct mode ("not in allowed_segment_extensions"), so the recording stayed at 0 bytes while it cycled through every candidate. The extension relaxation now applies to direct mode as well as the local proxy path.
- The fallback proxy now works for streams whose segments live on a different host than the playlist, and for playlists that pack segments into one file with byte ranges. Previously it refused those segments (403 "Unknown upstream host") and ignored the byte range, so every segment failed. The pinned proxy is patched at image build (`scripts/patch-hls-proxy.py`); the build fails if the patch stops matching.

### Changed
- Finishing a recording is one code path for a normal stop and for a recording finalised at boot. The boot path now also warns about lost segments and runs commercial detection, and a crash between the remux and the announcement no longer leaves an `.mp4` that is never announced or organised.
- Library delete, rename and download now refuse symbolic links, and a file is protected while it is being remuxed, organised or scanned for ads, not only while it records.
- A session file whose output path is outside the permitted folders is dropped at boot instead of finalised.
- Team and sport names in filenames are capped at 60 characters.
- The commercial-detection cut backup is now hidden (`.<name>.original.mp4`), so Plex and the library list do not mistake it for a second copy.

## [0.11.0] - 2026-10-20

### Added
- **Events** tab (and header button): save the listing pages you use (on the server, so every device sees them), list a page's games grouped live / by day, tick several and schedule them all at once, each starting 5, 10 or 15 min before its listed time and ending after the league's usual length. Already-scheduled, untimed and finished games are marked and cannot be ticked. API: `GET/POST /api/event-lists`, `DELETE /api/event-lists/{id}`.
- A recording started from an event page re-checks it when two of its sources die, and swaps fresh working links into the dead slots (never the one recording), skipping the links it already holds. Automatically at most once per 10 minutes, never delaying a scheduled start; also on demand with **Re-check event page** on the card (`POST /api/recordings/{id}/rescan`).
- **Find 3 streams** ranks what it finds: up to six working streams are measured (real resolution, frame rate, bitrate, download speed against real time) and the best three fill the slots, best first; a stream that cannot keep up ranks last. Backups are taken from different real sources where possible: links that relay the same origin feed through different edge servers count as one source, since they fail together. `PVARR_RANK_STREAMS=0` keeps the old page order.
- **Find 3 streams**, a scheduled start, and a mid-recording re-check log one line naming each picked stream's host and what it measured (`Find picks: #1 … 720p · 1.8 Mbps · 14.5x real-time; …`), so an unattended recording shows why it chose its streams. A backup that relays the same feed as an earlier pick is marked `[same source as #N]`, with the number of distinct sources at the end.

### Changed
- **Find 3 streams** probes up to 40 links on an event page, up from 20. It stops once it has enough working ones: three, or up to six to rank when ranking is on. If those six all play one feed (several sites relaying one origin), it keeps probing, up to ten working links, for one that plays a different feed, so a backup can come from it; only that extra link is measured.

### Fixed
- A listing page on the internet could name a game link into the local network, and scheduling it made PVArr fetch it and trust private streams there. Such links are now left out (a listing page on your own network keeps them).
- At phone width the header pushed the page sideways; the buttons now show just their icons there.
- A recording was finalised mid-event after its third restart in total, however long it had run fine since the last one: `PVARR_MAX_RESUME_ATTEMPTS` counted for the recording's whole life. Now a resume that keeps recording for 10 minutes starts the count over, so only a real restart loop is stopped.
- A re-check that found working links but had no failed source to replace said "nothing new to swap in". It now says how many it found and that no source has failed.
- **Force Failover** stayed greyed out once a recording reached its last source, although the server wraps back to the first. It is now disabled only for a single-source recording.

## [0.10.0]

### Added
- `GET /api/health`: 503 when a session says "recording" but has written nothing for `PVARR_WEDGE_SEC` (default 300 s). The Docker and compose healthchecks use it instead of `/api/status`, which stayed 200 for a wedged session.
- **Read game** on the event page box: fills in Sport, both teams, Start at and End at from what the page says about the game (schema.org event data, "A vs B" text, a machine-readable start time, a LIVE label), or lists the games on a page that links to many so one can be picked and scheduled (`POST /api/event-info`). **Find 3 streams** also fills in Sport and the teams.

### Changed
- A rebroadcast channel keeps retrying a dead upstream (with the 60 s backoff cap) until it is stopped, instead of ending itself after `max_cycles` laps.
- hls-proxy is started with `HLS_PROXY_BIND=127.0.0.1` explicitly, so an inherited environment variable cannot expose it.

Full notes: [docs/release-notes/v0.10.0.md](docs/release-notes/v0.10.0.md).

## [0.9.0]

### Added
- Each comskip run appends the recording's length, ad time and ad share to `/config/comskip-stats.csv`.
- **Ad Stats** dashboard tab: share of recorded time that is ads, overall, by league and per recording (`GET /api/stats/ads`).

Full notes: [docs/release-notes/v0.9.0.md](docs/release-notes/v0.9.0.md).

## [0.8.3]

### Fixed
- A recording with an end time no longer stops early when a stream ends itself mid-event (FFmpeg exits cleanly on a flaky upstream). Before the end time that now counts as a drop and fails over.

Full notes: [docs/release-notes/v0.8.3.md](docs/release-notes/v0.8.3.md).

## [0.8.1]

First public release.

### Added
- `TZ` passed through in `docker-compose.yml`, so recordings are dated in local time.
- Issue and pull request templates, `SECURITY.md`.

### Changed
- The optional hls-restream-proxy dependency is pinned, and a failed download now fails the image build.
- README rewritten for newcomers; reference material moved to `docs/`.

Full notes: [docs/release-notes/v0.8.1.md](docs/release-notes/v0.8.1.md).

## [0.8.0]

### Added
- Scheduling a recording from an event page.
- `PVARR_FLARESOLVERR_TIMEOUT` environment variable and clearer FlareSolverr messages.

### Changed
- Failover to the next source happens in about 20 seconds.
- A scheduled job leaves the list as soon as its recording starts.

Full notes: [docs/release-notes/v0.8.0.md](docs/release-notes/v0.8.0.md).
