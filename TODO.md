# PVArr - Implementation TODO

The project's working log: what was built, why, how it was proven, and what is
still open. Newest phases are at the bottom.

Sites are never named here. Upstreams are "provider A/B/C/D", pages that list
several stream links are "event pages" (`app/aggregator.py` in the code), and
recorded broadcasts are "network A/B". Site-specific field notes live in a
separate private notes repo and must not be copied into this one, its commit
messages, tests or screenshots. See README "Scope".

Everything finished is in the private notes log (phases 1-33, through v0.11.0) and the release notes (`docs/release-notes/`, `CHANGELOG.md`). Only open work and standing decisions stay here.

## Decisions (closed, not open work)
- **Quantified AI footprint figures — will not add.** The build was never
  instrumented, and providers do not publish per-token energy for frontier
  models. Any gram-of-CO₂e or litre-of-water figure produced now would be
  fabricated — exactly the failure mode a transparency section exists to
  avoid. Reopen only if real provider usage data becomes available.
- **Footprint section rewritten in an anarchist/luddite register** with
  carbon-offset donation links (Cool Earth, Clean Air Task Force, Wren —
  all three URLs verified live). The "we don't know and they won't say"
  position is unchanged; only the voice moved.
- **Authentication: accepted risk, will not add.** Deployment is a trusted LAN
  behind a firewall. Documented prominently in the README instead. Revisit only
  if this is ever exposed — note that adding Basic auth would break the Plex and
  Emby tuner fetches unless `/live/*` is exempted or given a token parameter.

## Followed teams went blind when the list pages were refused (2026-12-30)
- [COMPLETED] Symptom: a followed team's game was not scheduled and nothing said so. Both saved list pages began refusing
  the FlareSolverr read that day (every earlier day's reads had worked), and only the log and the panel's "Last check"
  line showed it. Now a page that fails two reads in a row sends one notification.
  `test_a_page_that_stays_unreadable_is_reported_once`.
- [COMPLETED] A second list page that needs no FlareSolverr could not stand in: it named its games in the link text and
  put start times in `data-ts`, and the reader looked only at link titles. It reads both now; against the saved page, 94
  games where there were none. `test_listing_page_that_names_games_in_the_link_text`.
- [COMPLETED] The readable pages that carry college games gave no usable start time (none at all, or one without a time zone),
  short school names, or no sport, so a followed college game was still skipped. The reader now accepts short names when the
  link names the league and marks a league it only guessed; `follows.fill_from_schedule` takes the start and the league from
  the public schedule. `TestFollowedGameFromPublicSchedule`. Against two live pages the same evening, both gave the
  followed game its right league and time; one had listed it as another sport.
- [COMPLETED] The public schedule answered with only the ranked and featured college games (4 of 51 that day), so the game id
  lookup (v0.24.0) missed most college games. It asks for all of Division I / FBS now.
- [PENDING] Prove live: a followed game scheduled from such a page and recorded.
- [PENDING] A followed game listed on two pages is scheduled from the first one read; the other page is not a fallback if
  its links do not work.

## Playlist token renewed on every reload (2026-12-27)
- [COMPLETED] Symptom: a recording with one working source dropped every ~35 s and lost ~10 s each time (142 s without
  data in the first 9 min). The playlist URL's token was good for 30 s; each reply carried the next token on its segment
  links, and FFmpeg kept reloading with the first until it was refused. Fix: the probe flags such a playlist
  (`rolling_token`), it is read through the loopback relay, and a reload refused with 401/403/410 is retried with the
  newest token the playlist handed out, which then stays in use. A playlist whose first token keeps working is untouched.
  Proven by `TestPlaylistTokenRenewedOnEveryReload` and live: 75 s unbroken from the same source, then the recording itself.
- [COMPLETED] Same recording, next symptom: the source published in bursts up to ~12 s apart, and with the segment download
  that reached the 15 s freeze timeout every few minutes. Each trip dropped a live connection to reconnect to the same
  source and lost ~15 s. With no other source to move to, a freeze now takes at least 30 s (`ONLY_SOURCE_FREEZE_SEC`);
  with a backup the timeout is unchanged. `test_the_only_source_gets_longer_before_it_counts_as_frozen`. Live proof, same
  evening: two hours on the patched build with pauses of 16-18 s waited out on the same connection, and none abandoned as
  a freeze. The one drop in that time was the source ending its stream, which this does not address (~50 s without data).
- [COMPLETED] Same recording, after it ended: the remux had a fixed 10-minute limit, too short for a 9 GB file on a busy
  disk moving ~10 MB/s. The limit now grows with the file (`remux_timeout`, 2 MB/s at the slowest).
  `test_the_time_limit_grows_with_the_file`. A remux that fails still keeps the `.ts`.
- [PENDING] Only a playlist that lists segments is flagged. A master playlist whose variants roll their tokens is not;
  wait for a real case.

## Held browser session for in-page decrypted playlists (2026-12-18, in design)
- [COMPLETED] `pngwrap`: a third segment packing, a minimal PNG (a tiny image's chunks, no IEND) followed by plain
  MPEG-TS, is unwrapped by slicing, with no image decode. Test `test_plain_ts_after_a_minimal_png_is_unwrapped_without_a_decode`;
  a real segment of this kind unwrapped to 1080p60 H.264 + AAC.
- [PENDING] Held session (sponsor chose it, 2026-12-18): the sidecar keeps a page open for the recording, keeps the
  playlist the page itself decrypts, and PVArr's relay fetches the listed segments directly. Design review done
  (Architect, Security, DevOps); must-fixes before building: the relay allows a private address only for the exact
  sidecar session URL at index 0 (segments stay public-only); sessions keyed by recording so resume/failover replace
  rather than leak; held pages in their own Chromium and counted against `PVARR_BROWSER_MAX_PAGES`; start one only
  when the in-page decrypt was seen, and only from a recording's connect path; Host-header check on the sidecar API;
  playlist caps (1 MB, 20k lines, few hosts); reaper ~25 s, crash ends the session at once.
  Gate first: prove the page keeps refreshing its playlist for 30+ min with segment downloads blocked or stubbed,
  on a moving feed (a 2026-12-18 test feed was frozen at the source, so that run proved nothing).
  2026-12-20 gate run: the provider that prompted this design no longer serves a playlist at all; its player now
  receives video over a WebSocket into the page's media buffer, so there is nothing for a held session to read.
  Parked until a player that builds its playlist in the page is seen again; recording WebSocket delivery would
  be a different, heavier design (capturing what the page feeds its media buffer).

## Game id is a hint, not proof (2026-12-18, released in v0.24.2)
- [COMPLETED] Symptom: a scheduled game recorded ~75 min of a regional channel relay airing studio shows,
  with healthy stream numbers and no alert. The relay's playlist path carried the game's id, which v0.24.0
  treated as proof: it switched the score-bug check off and pulled the recording back after a freeze.
  Fix: the score bug is read on id-carrying sources too; a source that goes `SCOREBUG_WINDOW_SEC` without the
  teams (the "not on screen" alert) loses the id's preference until they appear. Proven by
  `test_an_id_named_relay_airing_other_programmes_loses_its_proof` and
  `test_a_proven_source_is_left_alone_but_still_read`, which fail on the old code. RCA:
  `docs/incidents/2026-12-18-id-named-relay.md`.
- [COMPLETED] Browser sidecar: page console output is dropped before it reaches the driver (it was relayed
  over the debugging connection; a page timing large console tables read that as a reason to leave for its
  home page). A page that sends the browser to its home page now says so in the result. Fixtures
  `/slowlog.html` and `/away.html`; both tests fail on the old resolver.
- [PENDING] A player that decrypts its playlist in the page is out of scope (README Scope); when every
  working link of an event is one relay airing other programmes, PVArr can only warn. Consider whether the
  "not on screen" alert should also trigger an event-page re-check.

## Browser sidecar driver crash (2026-12-18, released in v0.24.2)
- [COMPLETED] Symptom: a page crashed Playwright's Node driver ("Frame has been detached"). The sidecar stayed
  healthy but every resolve after it failed with "browser unavailable" until the container was restarted by hand; a
  scheduled game found no stream for the rest of its window. The resolver could relaunch Chromium but not the driver.
  Fix: when a launch fails, stop the dead driver, start a new one and launch once more. Proven by a new test that
  SIGKILLs the driver mid-session: it fails without the fix and passes with it.

## CI runners (2026-11-04)
- [COMPLETED] CI stays on `ubuntu-latest` (sponsor, 2026-11-07): pinning means a bump every runner generation; the jobs only need Python and Docker, so a new Ubuntu is low risk and a failure shows on the next push. Moved `actions/checkout` to v5 and `actions/setup-python` to v6 (Node 24), which clears the Node 20 deprecation warning.

## Wrong-game mark (2026-11-05, released in v0.15.0)
- [COMPLETED] **Wrong Game** button (`POST /failover` with `wrong_game=true`): the mark is per feed, so failover, `fresh_link_plays` and resume skip every link resolving to it. Symptom: ~40 min of the wrong game because every backup was the same feed. `TestWrongGame` plus a live dev-instance run.

## Channel preferences and picture check (2026-11-28)
- [COMPLETED] Picture check (`quality._picture`, FFmpeg `blockdetect` on 1.5 s of an already-downloaded segment; `mark_soft` sorts >20% blockier streams after clean ones) and preferred channels (`PVARR_PREFERRED_CHANNELS`, whole words in a link's event-page row text or URL). Symptom: 2h40m of a 1.7 Mbps 720p re-encode outranked the broadcast feed. `TestChannelPreference`; released in v0.21.0 (2026-11-28).
- [PENDING] **Field proof and calibration.** On the next games: does pick 1 look
  good, and do event pages name the broadcast in a row often enough for keywords to
  matter? Tune `PICTURE_MARGIN` (20%) from the `block` numbers in the picks log.
  Known limits from the design review (2026-11-28): a stream whose picture was not
  checked (slow downloads used its slot, or the budget ran short) counts as clean;
  any text in a link's row can match a keyword (the page is trusted that far, and
  a match never beats "keeps up"); the event-page re-check only refills dead slots,
  so a preferred link it finds is never promoted to the primary. Not built: leaving
  a healthy stream when a preferred one appears mid-game. Also from the review: the
  ffprobe call now accepts segment formats only, and the base/anchor link patterns
  are bounded (an unclosed tag made a padded page take minutes to parse).
  - [PENDING] **Preferred-channel resolution floor (2026-12-03 field case; released in v0.23.0, 2026-12-12; live proof not logged yet).** The
    first live run with preferred channels set matched the wanted broadcast, but its
    only link measured 360p at 0.7 Mbps; it was ranked above a 720p60 feed, became
    pick 1 and froze within 30 s (failover to the 720p60 feed worked). Now
    `PVARR_PREFERRED_MIN_HEIGHT` (default 720, 0 = any, Settings tab): a preferred
    link measured below it is ranked like any other stream and the Find list says
    why; an unmeasured height keeps the preference. Proven by
    `test_a_preferred_channel_below_the_floor_is_not_preferred` (the field numbers).
    Deployed to the test bed mid-game from `main` (sponsor's request); live proof
    on the next scheduled game.

## Game id from the public schedule (2026-12-14)
- Released in v0.24.1 (2026-12-14; the v0.24.0 tag built no image, a test failed on the UTC runner).
- Symptom (same game as the score-bug switch below, later on): pick 1, a preferred
  network's channel feed, carried the game for 40 min, froze, and on a manual switch back
  was showing another sport again. The next backup froze and the recording sat on a 360p
  backup with no way back up. One backup's playlist path carried the game's id from the
  public schedule all along; it was proven right by hand and recorded the rest of the game
  in 720p. The sponsor has seen preferred-channel-but-wrong-sport before.
- [COMPLETED] **Built:** `tags.game_id` looks the game up in the team-list provider's
  schedule (league, both teams, the day in local time and UTC, now and 3 h on; at most four
  10 s requests, off the event loop). `quality.carries_id`: the id as a whole number in the
  playlist path (never the query). Pick time: such a link ranks above every preferred
  channel among those that keep up. Recording: failover goes to an answering proven backup
  first; `_check_game_switch` moves off an unproven source after 2 min without a fresh
  sighting of the teams (10 min), at most 4 times. Score-bug sightings now go stale where
  a switch can use them (hockey, or a known id): a confirmed source is re-read every 2 min.
  Scheduled scans pass the id to the recording; manual starts and resumes look it up on a
  daemon thread.
  - Proven by `TestGameId` (9 tests: schedule parsing, a failed lookup tries the next day,
    whole-number path match, outranking a preferred channel, the field timeline's switch
    and its 2-min wait, a fresh sighting holds and a stale one does not, a proven source is
    left alone and not read, failover order, dead/marked targets and the cap) and a live
    lookup for the field game: found, matched the backup's playlist, not the channel feed.
  - [PENDING] Field proof: how often event pages offer a stream carrying the id.
  - [PENDING] Streams with no id still rely on the score bug. Next idea if that is not
    enough: compare a frame of an unproven source with one from a proven or confirmed
    source (same picture = same game), which needs no team names and no OCR tuning.
  - [COMPLETED] Switch-back cooldown (2026-12-18): a proven backup that froze in the last 10 min (`GAME_SWITCH_COOLDOWN_SEC`) is no switch target. Seen twice: switched back 11 s (2026-12-16) and 2.5 min (2026-12-18) after a freeze. Test: `test_no_switch_back_to_a_proven_backup_that_just_froze`.

## Score-bug switch, hockey (2026-12-14)
- Released in v0.24.1 (2026-12-14; the v0.24.0 tag built no image, a test failed on the UTC runner).
- Symptom: the first ~30 min of a hockey recording were another sport. Pick 1 relayed a
  channel airing other programming before the game (the same feed carried the game later);
  the score-bug check warned at 20 min but only warns. Pick 1 then froze, pick 2 ran 7 min
  (also not the game), and only then did pick 3 take over. Pick 3 carried the game from the
  start (the event id in its playlist matched the schedule) but was ranked last.
- [COMPLETED] **Built:** with `tags.is_hockey` on the recording's sport, an unconfirmed
  source is read every 30 s for its first 20 min; after 2 min each standby round also reads
  the score bug on one recent segment of one backup, in turn (`quality.sample`,
  `scorebug.read_segment_letters`). After 8 min and 8 reads without the teams, the recording
  switches to an answering backup that showed them in the last 10 min (plain switch, not a
  Wrong Game mark; at most 2 per recording). Failover prefers a backup that has shown the
  teams, and a jump back to one does not count as a lap. Pick-time OCR in the ranking was
  considered and dropped: picks run before puck drop, and the ranking budget is tight.
  - Proven by `TestBugSwitch` (13 tests: the field timeline switches after 8 min and not
    before, no switch without a confirmed backup, a confirmed or non-hockey source is left
    alone, a dead or stale backup is no target, the cap, one sample per round in turn, a
    private address refused for a public link, the segment sampler).
  - Design review (Architect, Security, DevOps; 2026-12-14), acted on before commit:
    switches could repeat every ~10 min all game against a backup seen once (now: fresh
    sightings only, 2 per recording); sampling every backup every round blocked the monitor
    thread for minutes and cost 1-3 Mbps (now one backup per round, ~0.5 Mbps); fast reads
    for the whole game (now the first 20 min); the sample fetched private addresses for a
    public link (now refused, as in the ranking); a monitor-thread switch could override an
    operator's switch in between (now checked again right before switching).
  - Cost: about 7% of one core per recording for the first 20 min while unconfirmed, one
    segment download per 90 s while unconfirmed; nothing once the teams are seen.
  - Real FFmpeg and Tesseract in the container, `read_segment_letters` on 6 MB slices of
    the field recording: 2-3 s per read, but the teams matched on only 1 of 20 slices
    across the game (the 2026-11-28 broadcast read 14 of 22). On a broadcast like this
    the switch is safe (it needs a backup that showed the teams) but would rarely fire.
  - [PENDING] Find out why this broadcast's score bug reads so poorly (needs a look at
    frames, with the sponsor's OK) and tune the crops or filters on those frames.
  - [PENDING] Field proof on the next hockey games: time from puck drop to "shows the
    teams" on a backup, and no switch away from a right-game source.

## Score-bug check (2026-11-28)
- [COMPLETED] Score-bug check (`app/scorebug.py`, released in v0.22.0, 2026-11-28): every 2 min Tesseract reads the top and bottom strips of one keyframe from the recording's own file, **letters only** (never score or clock), and warns once per source after 20 min (4+ reads) without both teams; off without Tesseract, an unknown team or on a rebroadcast. Symptom: ~40 min of a regional channel airing other programmes, every link the same channel. An "ice on screen" colour check was rejected (bright ads read like ice). `TestScoreBugCheck` (11 tests); design-review fixes folded in (per-feed state, reads start at the new source's bytes, bounded reads, three failures turn it off). First live read 2026-11-28.
- [COMPLETED] False warning on a 720p feed (2026-12-03, released in v0.23.0): light-on-dark team codes; each strip is now read plain, inverted and thresholded (3 of 6 keyframes instead of 1). `test_each_strip_is_read_plain_inverted_and_thresholded`.
  - [PENDING] Image: `tesseract-ocr` with its data is an estimated 15-20 MB compressed; measure at the next image build.
- [PENDING] **Field proof:** the first live games on the new image. Expect "the teams
  are on screen" within minutes of puck drop and no false warning; note any pre-game
  show long enough to trip it. Hockey only proven so far; football/basketball bugs untested.
  Failing over by itself stays a later decision, on evidence.
  - [PENDING] **Football reads slowly (2026-12-06, two NFL games).** Both games warned
    after 20 min on a source that was the right game (one checked once by eye, frame
    deleted), and both sources read a team name later (about 65 and 24 min in).
    Frames often show no score graphic at all, only the network logo. Hockey has not
    warned falsely since the 12-03 fix. Options, simplest first: a longer window
    for football, or the check off for football until calibrated. Decide on one more
    football game's numbers.

## Settings tab (2026-11-28)
- [COMPLETED] Settings tab (released in v0.21.0, 2026-11-28; sponsor request): `app/settings.py` keeps 11 often-tuned knobs in `config/settings.json` and puts saved values into the environment, so no restart; a saved value wins over `.env` (sponsor's choice); paths, ports, tuner id and notification links are not settable. `TestSettings` plus a headless dev-instance run.
- [COMPLETED] The tab bar now stays pinned under the header while the page scrolls (2026-11-28; released in v0.22.0).
- [PENDING] **Decide: Host-header check (DNS rebinding).** Raised in the settings review: a web page the
  operator visits can rebind its hostname to the PVArr host and become same-origin. Every route was already
  reachable that way; the Settings tab is the first whose change lasts (e.g. commercial `cut` with no original
  kept). Option: Starlette `TrustedHostMiddleware` with allowed hosts from an env var. Risk: a wrong list
  locks out Plex/Emby tuner fetches. Fits with the "Authentication: accepted risk" decision above; sponsor call.

## Roadmap to v1.0 (sponsor-approved 2026-11-09; replaces the 2026-11-05 roadmap)
Re-ranked after five game nights, three daily link checks and three measurement
nights for the browser sidecar. What they showed:
- Within one week six link families that the plain probe could read began to need
  the browser, and one event page had 21 links with none readable without it. The
  sidecar's limit (4 links, 45 s, one page at a time) is now what holds discovery
  back; a miss runs about 33 s, so two misses use the whole budget.
- Freezes cost more than lost segments: 6-20 freeze failovers a game at about 25 s
  each, against 4-25 lost segments.
- A wrong game was recorded on three of five nights.
- The recording volume was close to full before four of five games.

**v1.0 means hands-off on the sponsor's test host** (sponsor, 2026-11-09):
1. Follow a team works end to end: a followed team's game is scheduled, resolved,
   recorded and ended without anyone touching it.
2. Ten scheduled games in a row, each with at least 97% of the programme present
   (time without data plus lost segments at most 3% of the scheduled length), no
   wrong-game minutes and no manual switch, mark, restart or hand-captured link. A
   miss resets the count and gets an entry here.
3. Names frozen: env vars, API routes (`docs/api.md`), session and schedule file
   formats. The README says what v1.0 promises.
4. No open item where data was lost for an unknown reason.

Done from the earlier roadmap:

- [COMPLETED] **Quick wins** (2026-11-05, released in v0.15.1): "N real sources" badge, standby checks of each backup every 90 s, stream rate on the card, lost-segment notification. `TestStandbyAndAlerts`.
- [COMPLETED] **Browser resolver sidecar** (optional `pvarr-browser` container, Playwright Chromium + ad blocker), shipped in v0.18.0 (2026-11-08); go/no-go closed 2026-11-09: 1-3 new recordable sources per night, median 6-10 s per resolved link, no page over 1 GB.

Open, in order (each version still needs the sponsor's approval to ship):

- [COMPLETED] **v0.20: discovery that keeps up** (released in v0.20.0, 2026-11-12): measured why a sidecar miss takes ~33 s (its own nudge schedule; 4 of 7 "misses" were the filtering DNS answering `0.0.0.0`, now reported as DNS-blocked); wider sidecar budget before a game (12 links, two pages, 3 min); likeliest link host first; team-name check on page titles (warning only, numerals stripped); disk warning before a scheduled game. Whole-version design review (2026-11-11) folded in, each fix with a test.
  - [PENDING] Brittle test found while checking each commit: `TestFreezeFailover.test_a_freeze_moves_straight_to_the_backup`
    errors when run on its own (its fake FFmpeg launcher meets a command without `-i`), at v0.19.0 too, and
    failed once in a full run on a host under heavy disk load. It passes in a normal full run. Make it stand
    alone or drop it.
- [COMPLETED] **v0.23: follow a team** (released in v0.23.0, 2026-12-12, with the preferred-channel resolution floor and the score-bug read fix). (renumbered twice: v0.21.0 shipped channel preferences, the picture check and the Settings tab; v0.22.0 the score-bug check, 2026-11-28)
  - Built 2026-12-03 (`app/follows.py`, Events tab "Followed teams"): a follow list (league + team from the
    snapshot, up to 30, `config/follows.json`); 30 min after each read, and at once when a team or page is
    added, the saved list pages are read as the Events tab does and each listed game of a followed team
    (start within 48 h) gets an ordinary schedule: 5 min before the listed start (the Events tab's default
    lead; the sponsor chose this over resolving at T-20, 2026-12-03) to the league's usual length plus
    `PVARR_FOLLOW_KEEP_MIN` (30). Schedule creation now goes through one helper shared with
    `POST /api/schedules`.
  - Design review (Architect, Security, DevOps; 2026-12-03), acted on before commit:
    - Dedup keyed on the opponent's page text and the UTC date let a page listing a followed team against
      many made-up opponents fill the schedule list, and a game whose listed time moved across midnight
      UTC be recorded twice once its job had left the list. Now a followed team has one game at a time:
      an overlapping schedule or a claim within 12 h covers it.
    - Reads held the page lock up to minutes per page (FlareSolverr) with no limit, during recordings too,
      starving a live recording's source re-check. Now no reads while recording (re-looks every 5 min),
      a 10 min budget per read resuming at the next page, the first read 10 min after boot, and a job
      retrying after a miss counts as due at its next try, not its past start.
    - Page-written opponent names reached notifications and file names: cut to letters and . & ' -
      (60 max) unless the team list knows them. One notification per read, not per game.
    - At most 15 followed schedules wait (5 of the 20 stay free for the sponsor's own); claims capped
      at 500 and non-finite values dropped on load; a bad event skips itself, not the page; unreadable
      pages logged once per new reason; Find and Read game say when a followed read holds the lock.
    - A followed game's link that resolves into the LAN at its start fails the job rather than being
      fetched unattended (DNS rebinding; the general Host-header decision is still open below).
    - Known limit: two games of one team within 12 h (a doubleheader) count as one; the second is
      scheduled by hand.
    - Not done: per-page back-off for a page that always fails (the read budget bounds its cost); a
      recording's own teams are not checked against a pass, since no pass runs while recording.
  - Proven by `TestFollows` (12) and `TestFollowPass` (7): match by league and folded name, other leagues,
    untimed, far and finished games skipped, a game on now starts now, no re-pick after a cancel, a time
    shift or swapped teams, old and malformed claims dropped, a hand-made schedule wins, a 20-opponent
    flood gives one game, page names cleaned, per-pass limit and a broken event, store round trip/cap/
    corrupt/foreign schema, a pass makes the right window and one notification, gives way to a due check,
    reads past a retrying job, does not read while recording, a full list leaves the game for later, a
    rebound link fails without a fetch, routes. Full suite: 1004 tests green. Panel checked in headless
    Chrome on a dev instance (isolated dirs, no page reads).
  - Live proof on pop-os (2026-12-06, `:test` built from `main`): two NFL teams followed at 10:00;
    the first pass scheduled each one's game from the saved list pages (5 min before the listed
    start), a later pass added nothing (dedup held), and both games recorded hands-off to their
    window ends, overlapping for an hour with no lost data from the shared link.
  - [PENDING] Still to prove live: a cancelled followed game stays cancelled.
- [PENDING] **End on final** (split out of v0.23 by the sponsor, 2026-12-03; opt-in, after a design review): ask a
  public scoreboard for the game's status near the scheduled end and stop a few minutes after it reads
  final, so overtime is never cut. Status only: never score or clock, nothing stored, logged or shown. If
  the lookup fails, the scheduled end plus the kept time applies. This would be PVArr's first outside call
  at run time, so it stays off unless switched on and the README says so.
- [PENDING] **v0.24: fewer and visible gaps.**
  - Decide the freeze timer from at least three games of stall logs.
    2026-12-06 (two games): each source that carried most of a game logged 72-78
    stalls of 8-14 s over 2-3 h without one reaching the 15 s timer, then either died
    outright (freeze at 15 s, one gap of about 2 min while every link re-resolved) or
    ended cleanly an hour before the window did (the remaining hour switched between
    links that froze within a minute or two). Zero or one lost segment per game.
  - Measure where the ~25 s of a failover goes; if connecting dominates, reuse the
    playlist and headers the 90 s backup check already resolved.
  - **Gap map** per recording (where, how long, which source) on the Library card.
  - Refetch a failed segment from a mirror of the same feed (same `source_key`),
    only where PVArr fetches the segments itself (the relay); build it only if
    segment loss is still above about 1% of a programme after the items above. The
    other half of the old "fewer gaps" item, stepping down to a lighter level,
    shipped in v0.16.0 and still waits for its first field proof.
- [PENDING] **v0.25: release candidate.**
  - [COMPLETED] Review follow-ups (2026-12-20): compose `init: true` and healthcheck
    `start_period: 60s`; a rebroadcast channel stopped by a shutdown keeps its session
    and resumes (`test_a_channel_stopped_by_a_shutdown_keeps_its_session`); the remux
    writes `<name>.part` and renames it, so a kill leaves nothing under the final name
    (`test_a_remux_killed_part_way_leaves_no_file_under_the_final_name`); commercial
    detection and break cards run under `nice -n 10 ionice -c3`, one detection at a time
    (`TestCommercialDetectionIsGentle`). Each test fails on the old code. Dropped:
    putting remux/comskip children in the process registry (with an init and the
    container stop they die with it; only a non-container install could leave one).
    Design review (Architect, DevOps) the same day: an operator stop overtaken by a
    container stop was re-read as a shutdown, which would bring a stopped channel back
    at every boot (stop reason is now sticky,
    `test_an_operator_stop_is_not_downgraded_by_a_later_shutdown`); a detection queued
    behind another was counted as an attempt and could start after a shutdown began (the
    lock now covers the check and the count,
    `test_a_queued_detection_is_not_counted_or_started_after_a_shutdown`); the idle disk
    class only works under the BFQ scheduler, so the README says so.
  - [PENDING] A `.part` left by a killed remux is cleared only when the next remux
    targets the same name; if the resolution retag picks another name it stays on disk.
    A boot sweep would close it.
  - Still open: remove `detect-headers` (kept while installs without the sidecar
    still use it); prove that a restart mid-recording resolves its links again
    through the sidecar; freeze and document the names; README "How it differs";
    close or archive the stale open items further down.
- [PENDING] **v1.0.0** when the four criteria hold. The ten-game count starts with
  the first followed game recorded on v0.23.

Not pursuing: stitching different broadcasts together, site-specific
code, DRM, a built-in player, transcoding, a bookmarklet (the sidecar covers it),
an arm64 image (until someone asks), sending every recording through the relay
(an architecture change for a small gain).
Scorebug OCR was on this list (2026-11-05, in favour of the page-title check); reopened 2026-11-28 by the sponsor for the score-bug check, after a whole channel airing other programmes got past the title check.

## Longer-term candidates
- A retention/cleanup policy for old recordings on disk. Not planned: the full
  volumes seen so far were other data on the host, which the disk warning in v0.20
  covers without deleting anything.
- Integration coverage for the notification webhooks (currently mocks only).

---

## Completed before 2026-11-02 (detail: CHANGELOG and `docs/release-notes/`)
- [COMPLETED] Library organisation, `PVARR_LIBRARY_DIR` (2026-10-24, v0.11.1). Season = calendar year (sponsor decision), so an NFL season splits across two folders. Not built on purpose: a library on a separate mount, .nfo sidecars, a sports-database lookup, retro-tagging, a category-folder setting. Plex indexing confirmed by the owner 2026-10-31.
- [COMPLETED] Direct-mode extension refusal and hls-proxy cross-host/Range fixes for byte-range `.image` segments (2026-10-25, v0.11.1; `scripts/patch-hls-proxy.py`).
- [COMPLETED] Episode titles missing in Plex: remux writes `<Team A> vs <Team B>` as the title tag and the chapter write keeps it (2026-10-26, v0.11.2; `test_title_tag_survives_remux_and_chapters`).
- [COMPLETED] Real-source counts and non-video links: a link whose sampled segments are all non-video is never picked, the page check counts independent sources (a letter per feed), and byte-range segments are measured at their range (2026-10-28, v0.12.0; `test_not_video_is_never_picked_and_the_page_is_summarised`, `test_measure_reads_the_video_at_the_byte_range`).
- [COMPLETED] Extend a running recording: `POST /api/recordings/{id}/end`, card buttons +15m/+30m/+1h/Edit, Events tab "Keep 0/15/30/60 min after" (2026-11-01, v0.13.0). Not built: editing a waiting schedule's end.
- [COMPLETED] Schedules that find no stream say why: `miss_kind`/`fixable` badges (not listed yet, blocked, page error, no stream) and up to five fixable links with a hint and Record manually (2026-11-01, v0.13.0).

## DNS-blocked sources (fixed 2026-10-25, released in v0.11.2)
- [COMPLETED] A live source's segment CDN began resolving to `0.0.0.0` (DNS blocklist) after a container recreate: now classified as blocked by DNS, failed over at once and the event page re-checked. Live: one Find reported 14 of 36 links blocked by DNS and recorded from the one that worked.
- [COMPLETED] Why it recorded ~40 min first: not provable after the fact; the sponsor's deployment now gives the container public DNS (`docs/troubleshooting.md`).
- [COMPLETED] Boot no longer runs commercial detection inline (2026-11-04, released in v0.14.2): sessions resume first and finalising runs on a background thread; a clean shutdown marks sessions so their resume costs no attempt (capped at 10). Four tests that fail on the old code.
- [COMPLETED] (2026-12-20, see v0.25 in the roadmap) Follow-ups from that review: `init: true` (or tini) so PID 1 reaps children; remux and comskip children are not in the process registry, so a shutdown leaves them to die with the container (outside a container they can outlive PVArr); run comskip under `nice`/`ionice` and cap concurrent remux/comskip runs; the compose file's healthcheck sets no `start_period` (the image's is 10 s), which matters less now the server comes up before finalising. Also seen: a rebroadcast channel's session is removed before the shutdown check in `_on_complete`, so a channel does not come back after a clean restart although `resume_decision` says it should; and a remux killed part-way leaves a partial `.mp4` the next attempt may name around.

## PNG-wrapped segments and JSON segment-list playlists (built 2026-11-02, released in v0.14.0)
- [COMPLETED] PNG-wrapped segments and JSON segment-list playlists (`app/pngwrap.py`, `probe.as_playlist`, `PlaylistRelay` unwrapping and prefetching): a live game had recorded 0 bytes for 21 min. Bounded against decompression bombs; the PNG decode is the bundled FFmpeg. `TestPngWrappedSegments`, `TestJsonSegmentList`; live the same evening (0 to 4 recordable links).
- [COMPLETED] A page refused with 401/403 is fetched once more with the browser TLS profile, and a playlist whose segment check fails is kept only as a fallback while the player's other playlists are tried (`TestProbeFindsTheWorkingPlaylist`; live: a third independent source).
- [COMPLETED 2026-11-02] The single-URL probe sniffed only bytes 0-2047 and could call an image-only stream "resolved". A PNG first segment is now fetched whole: video packed inside is unwrapped (above), an image without video fails the check with "segments are images, not video". Byte ranges in the single-URL probe are still not sliced.
- [PENDING] If an upstream re-signs segment URLs on every reload, each reload looks like new segments: up to four extra image fetches and cache churn. Not seen yet; keying on the path alone could merge distinct segments, so it waits for a real case.
- [PENDING] Live page check showing both providers picked as independent sources, and a full game recorded on them.

## Open after the 2026-11-02 evening
- [PENDING] Provider A (JSON segment list, PNG-wrapped) froze for 15 s twice in about 40 minutes of one game, with no relay error logged; each cost ~25 s and a failover to a slower source, then a manual switch back. Cause unknown: find out whether the JSON list stopped advancing, a segment fetch hung, or the relay's prefetch fell behind.
- [PENDING] On a loaded 3-core host, FlareSolverr took 95-120 s to solve an event page against PVArr's 120 s limit, so Events-tab loads sometimes time out. Measure before raising the limit.
- [PENDING] Nothing stops a working link that plays a different game from being recorded under the scheduled game's name (seen on a college game where every playable link was another game). Needs a design idea before code.

## Open after the 2026-11-03 evening
- [PENDING] Every candidate froze ("no data for 15 s") every 3-25 min over a 3 h hockey recording, across three providers. The relay host's container resolver logged 60+ timeouts to its first upstream DNS server in that time, several within a minute of a freeze, but two freezes had none nearby. Host DNS order changed (local override); re-measure freezes on the next game before calling DNS the cause.
- [COMPLETED] Refuse a failover to a backup whose playlist path carries a different event number (`quality.event_number`, generic, released in v0.19.0, 2026-11-09). `TestEventNumberMismatch`.
- [COMPLETED] A relay reply cut off by FFmpeg no longer logs a `ConnectionResetError` traceback.
- [COMPLETED] The "FFmpeg said" line on a freeze reports only stderr from the last 60 s, or the newest line with its age (2026-11-04, v0.14.2). `test_failure_reports_only_stderr_from_near_the_failure`.
- [COMPLETED] A lap in which any candidate delivered data no longer counts as fruitless (it had ended a working recording as `completed_partial`; 2026-11-04, v0.14.2). `test_lap_that_delivered_data_is_not_counted_as_fruitless`.
- [COMPLETED] The event-page re-check probes a fresh link before swapping it in and keeps the failed source if none plays (2026-11-04, v0.14.2). `test_rescan_keeps_a_failed_source_when_the_fresh_link_does_not_play`.
- [COMPLETED] comskip's 73 min on a 2.7 h 720p60 recording measured: 29 min alone (~6x real time for 60 fps), so roughly 2x normal that evening, likely a parallel manual analysis run; no code change.

## Protocol-relative base64 stream URLs (fixed 2026-11-02, released in v0.14.1)
- [COMPLETED] Protocol-relative base64 stream URLs (`Ly9...`) are decoded. `test_protocol_relative_base64_stream_url_is_decoded`. Recording one is still unproven (its playlist was 404 at the time).

## College games got the wrong league (fixed 2026-11-02, released in v0.14.1)
- [COMPLETED] A college basketball game was scheduled as NCAAF: "ncaab"/"cbb" are NCAAM aliases, and a league or sport word in the URL narrows the shared leagues. `test_college_league_follows_the_label_or_url_not_the_first_sport_both_schools_play`.

## Segment loss investigation

### Live session 66954d39, 2026-10-04 (local container, v:latest) -- cause 2 confirmed  [PENDING]
- Source: provider B, direct mode, 720p, ran 20:22-00:01 UTC.
- **584 segments lost, all 584 "expired", 0 failed to download.** Steady
  2-8/min from minute 3 to the end. So it is candidate cause 2 (falling behind
  the live window), not cause 1 (fetch errors) -- `-seg_max_retry` would not
  have helped this session.
- Final MP4 2125 MB over ~3h39m = ~1.3 Mbit/s against ~1.8 Mbit/s for this
  source class: roughly a quarter of the programme missing.
- Container CPU 5%, host idle afterwards; nothing pointed at local CPU.
- Candidates 1 and 2 were the **same URL**, so failover could not help.
- End: stream stopped at ~23:59, both candidates froze, lap cycling, remux OK.
- Next: measure segment duration / window length / per-segment fetch time on
  that provider (needs sponsor approval for an outside connection), then
  reproduce locally with a short window + slow segment server.
- **Outside probe, 2026-10-05 (sponsor-approved, one use):** playlist already
  404 -- stream over, token dead. Nothing measured. Per-request approval is
  needed again for the next live game.
- **Timestamp gaps in the finished MP4** (packet PTS only, no frames decoded):
  3.56h span, **423 gaps, 34.8 min missing (16%)**. Gap sizes: 316 x 4s,
  102 x 8s -- so **segments are 4s** and one or two vanish at a time. Median
  13-16s between gaps (p10 12s, p90 44s): a steady **get-three-lose-one**
  rhythm the whole game, not bursts. Network hiccups would come in bursts.
- FFmpeg argv has no `-re`/`-readrate`, so FFmpeg is not throttling itself.
- Leading hypothesis (unproven): the source playlist window is ~3 segments
  (12s) but FFmpeg only sees a *new* playlist every ~16s (CDN caching of the
  playlist, or reloads landing on out-of-sync edge servers). Then a segment
  rotates in and out between two fetches and **never appears in any playlist
  FFmpeg reads** -- "expired", zero failures, exactly this pattern.
- **Playlist probe, 2026-10-24 (sponsor-approved, on a different source from
  the 10-04 session, whose provider was not confirmed to match):** polled the
  playlist every 1s for 2 min through the running container's own headers.
  117 of 117 requests OK, media-sequence advanced 31 in 120s (one per 4s, no
  jumps or reversals), **window = 15 segments (60s)**, `s-maxage=1`, no `Age`
  header, ~0.5s median fetch. The same recording had 0 lost segments after an
  hour. So the "3-segment window plus stale playlist" hypothesis does **not**
  hold for this source; it is still untested for the source that lost 16%.
  Next: repeat the probe whenever a game uses that source class.
- Decisive test (ran, owner confirmed 2026-10-31; results not written down here), next live game (scheduled 2026-10-25 afternoon, sponsor-approved): poll the playlist every 1s for 2 min, log
  media-sequence, window length, `Cache-Control`/`Age`, and which edge
  answered. Two minutes settles it.
- Likely fix if confirmed: a small playlist relay (design already sketched in
  Phase 18) that polls the source every ~1s with a cache-buster and serves
  FFmpeg a longer rolling window -- video still goes straight from the CDN.
  Architecture change -> sponsor decision.

## Commercial marking lost to a shutdown (fixed 2026-11-13, released in v0.20.1)
- [COMPLETED] Commercial marking survives a shutdown: the record stays at `stage="commercials"` until marking finishes, boot redoes only that step (three unfinished runs at most), and a shutdown does not wait on a recorder that is only marking. 11 tests plus an end-to-end stop during comskip in a throwaway container.
  - [PENDING] From that review, not done: a clean stop counts as an unfinished run like a crash does (the limit is three for that reason); scratch directories of a killed run stay in the container's temp folder until it is recreated. (Detection under `nice`/`ionice`, one at a time, landed with the v0.25 follow-ups on 2026-12-20.)

## Open items carried from completed phases

*From "v0.2.1 validated on the test server (2026-08-31)":*
- [PENDING] **PTS discontinuity across a failover, seen by a live rebroadcast
      viewer.** The channel itself works; what has still never been observed is
      a failover *while a client is watching it*. That remains the first thing
      to look at if Plex ever drops a channel mid-game. Recordings are
      unaffected and measured — only the live viewer path is open.

*From "Candidate 1's 404s: two bugs, neither of them the stream" (2026-08):*
- [PENDING] Whether candidate 1 *records* for the sponsor now. This proves the
      mechanism against a synthetic origin of the same shape; it does not prove
      that particular provider stays up.

*From "Phase 25: Event page -> first three working streams" (2026-10-05):*
- [PENDING] If the cookie paste fails from the container but works in the
  browser, the `cf_clearance` cookie is likely bound to something the
  container does not share (IP or TLS client); FlareSolverr is then the only
  route.

*From "Phase 31-rescan: Re-check the event page when sources die" (2026-10):*
- [PENDING] Live re-check with `exclude` on the next event-page recording
  (container restarted onto 9c96d27 the same evening).

*Launch prep (2026-10-29):*
- [PENDING] README: add a short "How it differs" note. If you have an IPTV
  provider playlist, Dispatcharr (or DVarr for scheduled sports) is the better
  tool; PVArr is for web pages, with multi-source failover into one file.
- [COMPLETED] Break-card pass (`app/breakcards.py`) for sources that replace ads with cards, merged with comskip into one chapter write; first built on quiet audio + overlay, rebuilt on repeated pictures (below).
- [COMPLETED] Step down on a slow connection (2026-11-07, released in v0.16.0, sponsor request: keep the best quality, drop only when the connection loses segments): 4 counted losses in 5 min step to a lower level or a lighter different feed, back up after 20 quiet min, max 3. `TestStepDownOnSlowConnection`, `TestStepDownInTheLoop`. Open: first field proof needs a multi-level playlist or a lighter separate feed; a stall mid-segment logs no lost segment.
- [COMPLETED] The first card pass found nothing on two stitched hockey recordings (no steady overlay learned); resolved by the repeat-frame rebuild below.
- [COMPLETED] Hand-check the card pass's three disputed spans: moot. The stand-in key that disputed them (repeated footage) is now the detector.
- [COMPLETED] Break-card pass rebuilt on repeated pictures (2026-11-07, released in v0.16.0): a keyframe within RMS 3 of one 300+ s away, held 45 s, is a break; found all four sponsor-confirmed card spans on the hockey recording the old rule missed. Adds numpy. `TestBreakCards`. Limit: a card shown once is missed.
- [COMPLETED] Chapter remux keeps the file's mode bits and needs the file's size plus 5 GB free (2026-11-04, v0.14.2). `test_chapter_remux_keeps_mode_bits_and_checks_free_space`.
  - Won't fix: the shutdown/registry half (sponsor decision, 2026-11-04). PVArr runs as a container and `docker stop` kills these children; a registry for them would add moving parts for no real gain.
- [COMPLETED] The mid-recording event-page re-check logs the links that gave no playlist (capped at 20; 2026-11-07, v0.17.0).
- [COMPLETED] Freeze time is counted: every gap over 12 s between writes counts whole as time without data on the card, finish log and notification (2026-11-09, v0.19.0). `TestNoDataAndStalls`.
- [COMPLETED] Stall lengths of 8 s or more are logged per attempt, with a per-source summary at the end (2026-11-09, v0.19.0; sponsor: measure only). `TestNoDataAndStalls`.
- [PENDING] Decide the freeze timer from the measured stalls once a few games have logged them (wait longer on a source that has been healthy, or fail back sooner).
- [COMPLETED] The Referer that delivered data is remembered per feed across failovers (2026-11-09, v0.19.0). `TestRefererMemory`.
- [COMPLETED] Segments packed in WebP images (a short RIFF/WEBP header then plain MPEG-TS) are unwrapped by cutting the header (2026-11-07, v0.17.0). `test_webp_wrapped_ts_is_unwrapped_by_cutting_the_header`.
- [COMPLETED] Browser sidecar (`browser/`, image `ghcr.io/jlesterak/pvarr-browser`, released in v0.18.0 on 2026-11-08) and its PVArr integration (`app/browser.py`: only links the probe marks `devtools_m3u8`, bounded per link and in all, every returned playlist re-probed, private playlists refused, only the URL sent). Design reviews folded in, including resolving host names so a page cannot reach PVArr's API by its Docker name. `docs/browser-sidecar.md`. Open: an arm64 sidecar image (needs a native arm64 runner).
- [COMPLETED] Standby checks no longer call browser-only backups dead: with a sidecar configured, a `devtools_m3u8` page reads "unknown" (2026-11-19, released in v0.20.2).
- [COMPLETED] The event-page re-check counts links playing a wrong-game-marked feed as not working, so the browser look runs (2026-11-19, released in v0.20.2).
- [COMPLETED] (2026-12-20) One cause of the item below: an idle JW Player-based embed whose play button sits under
  an ad layer waited for a press that never came (the sidecar's scripted clicks skip classes containing "display",
  which JW's play button has). The nudge now starts an idle JW Player through its own API. Test
  `test_an_idle_jw_player_is_started` fails on the old resolver. That alone did not resolve the live link: its
  first stream request was a `manifest.ts` that redirects to the real `.m3u8`, and the segment filter aborted it.
  A file named manifest/playlist/master is now let through whatever its extension
  (`test_a_manifest_named_like_a_segment_is_not_blocked`, fails on the old resolver); the live link then resolved
  in 12 s.
- [COMPLETED] (2026-12-20) A page that lists a playlist refusing every header combination (403) never went to
  the sidecar (only pages with no playlist did), although the sidecar opening the same page got a working one;
  the hockey game that night recorded a regional channel's studio show from the only two feeds PVArr could open.
  Pages whose scraped playlists are refused (`headers`/`token`) now go to the sidecar too; a playlist URL given
  directly still does not. Test `test_a_page_whose_scraped_playlist_is_refused_goes_to_the_browser`. Live proof:
  deployed mid-game, the same page then resolved through the sidecar by itself and recorded the game. Related open idea: the in-recording re-check looks at one or two pages in the
  browser; when the score bug says the teams are missing, it could look wider.
- [PENDING] The browser sidecar saw no playlist on some event-page links that play in a normal browser (2026-11-19: 3 of 10 pages after 30 s each, one confirmed playing the right game in the sponsor's browser). Find out what the player waits for (a click, a nested frame, a consent overlay) and whether the resolver can do it.
- [COMPLETED] WebP-wrapped segments with up to 16 trailing pad bytes are unwrapped instead of refused as "not video" (2026-11-19, released in v0.20.2).
- [COMPLETED] The dashboard shows post-processing (`post_processing` in `/api/status`, amber header, list on Live Recorders) instead of "System Idle" (2026-11-22, released in v0.20.3). `test_status_reports_post_processing_until_it_ends`.
