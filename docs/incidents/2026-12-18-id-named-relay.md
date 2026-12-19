# 2026-12-18 A scheduled game recorded a channel relay airing other programmes
Status: closed            Severity: wrong data

## Symptom
A scheduled hockey game recorded for about 75 minutes with healthy numbers (3 Mbps, no lost
segments, one freeze) but the file held a regional channel's studio programmes, not the game.
The sponsor found it by watching the file.

## Impact
The whole recording was unusable. Nobody was told: no alert fired.

## Timeline (MST, from the recorder log)
- 18:55 The scan picked three links; one playlist path carried the game's id from the public schedule.
- 18:58 PVArr switched to that link ("plays the scheduled game"), as designed in v0.24.0.
- 19:32 That link froze; failover to a backup.
- 19:34 PVArr switched back to the id-carrying link 2.5 minutes after it froze.
- ~20:15 The sponsor reported the wrong content. Frames from every candidate, including a fresh
  link from an event-page re-check that also carried the id, showed the same channel's studio shows.

## Evidence
- Frames decoded from the recording at ~15 min and at the end, and from each candidate after manual
  switches: studio programmes on one regional channel, no game (verified).
- `tags.game_id` returned the right id; `quality.carries_id` matched it in the relay's playlist path (verified).
- `Recorder._check_score_bug` returned early for a source whose playlist carried the id
  ("the game id already proves this source"), so the screen was never read (verified in code).

## Root cause (verified)
v0.24.0 treated a game id in a playlist path as proof of content. A channel relay named its playlist
after the game while airing other programmes. That proof switched the score-bug check off, so the one
signal that could see the picture was never consulted, and the id pulled the recording back after a freeze.

## Why it was silent
The score-bug warning ("teams are not on screen") is exactly this alert, and it was disabled by the
same id that was wrong.

## Why we can't (fully) prove it
Not needed: the content is in the file.

## Actions
- Done: the score bug is read on id-carrying sources too; a source that goes 20 minutes without
  showing the teams loses the id's preference until they appear (tests in `TestGameId`).
- Done: no switch back to an id-carrying stream within 10 minutes of its freeze (D-0147).
- Done: the browser sidecar drops page console output and says when a page sends it to its home page.
- Not done, out of scope: a source whose player decrypts its playlist in the page.
