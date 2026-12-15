#!/usr/bin/env python3
"""
Score-bug check: are the recording's teams on screen?

A link can relay a whole channel rather than one game, and a channel can show
something else while its game airs on a partner channel. Nothing in the URL,
the playlist or the page title tells: every link may carry the same channel.
The broadcast's score bug does. It prints both teams' codes ("SJ", "COL") for
most of the game, and anything else on the channel shows neither.

So every couple of minutes the recorder hands this module the recording's own
file. One frame is decoded from its last 15 MB (10-20 s ago) (nothing is fetched, nothing
is written to disk), and the top and bottom strips, where score bugs live, are
read by Tesseract with **letters only** allowed. Digits are never read, so the
score and the clock never reach PVArr, its log or a notification. Only the team
codes that matched are reported.

A warning only (see Recorder._check_score_bug). Ads, replays, studio shows and
intermissions carry no bug, so one empty read means nothing, and a long pre-game
show can look like the wrong programme for a while.
"""

import os
import re
import subprocess
import time
from typing import FrozenSet, Iterable, List, Optional, Set

from app.check_deps import find_executable

# Enough of an MPEG-TS tail to hold a keyframe at the bitrates PVArr records
# (2 s GOPs are usual; 15 MB is 20 s at 6 Mbps, 10 s at 12 Mbps).
TAIL_BYTES = 15 * 1024 * 1024
# Time for one whole read (all steps) and for any one step of it: the
# monitor thread waits on it.
BUDGET_SEC = 25.0
STEP_TIMEOUT_SEC = 10.0
# At least this much of the current source must be in the file to read it.
MIN_NEW_BYTES = 2 * 1024 * 1024
# A decoded frame is at most 1080p; a PNG bigger than this is refused.
MAX_FRAME_BYTES = 8 * 1024 * 1024
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
# Where score bugs sit, as FFmpeg crop expressions (w:h:x:y): the top and
# bottom strips, upscaled 2x before OCR because bug text is small. Chosen on a
# 1080p recording (2026-11-28, TODO "Score-bug check"): tighter crops, 3x and
# inverted text read no better and cost more.
CROPS = ("iw:ih*0.22:0:0", "iw:ih*0.25:0:ih*0.75")
UPSCALE = 2
# Each strip is read as is, inverted, and as black text on white (bright
# pixels only). Light text on a dark team colour defeated the plain read on a
# 720p feed (2026-12-03: one keyframe in six matched; the three together,
# three in six). Six Tesseract runs every SCOREBUG_INTERVAL_SEC, under nice.
FILTERS = ("format=gray", "format=gray,negate",
           "format=gray,lutyuv=y='if(gt(val,170),0,255)'")
# Names shorter than this are not matched as words (codes are matched whole).
MIN_NAME_LEN = 4


def available() -> bool:
    return bool(find_executable("tesseract"))


def team_words(team_a: str, team_b: str) -> FrozenSet[str]:
    """What a score bug may print for either team: the snapshot's codes
    ("COL") and its one-word names ("AVALANCHE", "COLORADO"), upper case.
    Empty when either team is unknown: a check that can only confirm one
    side would warn on every game of the other."""
    from app import tags
    words: Set[str] = set()
    for team in (team_a, team_b):
        names, codes = tags.team_spellings(team or "")
        found = {c.upper() for c in codes if c}
        found |= {n.upper() for n in names if " " not in n and len(n) >= MIN_NAME_LEN}
        if not found:
            return frozenset()
        words |= found
    return frozenset(words)


def matches(text: str, words: Iterable[str]) -> Set[str]:
    """The team words in OCR text, matched as whole words only ("COLD" is
    not "COL")."""
    tokens = set(re.findall(r"[A-Z]+", (text or "").upper()))
    return tokens & set(words)


class OcrFailed(Exception):
    """A frame was decoded but Tesseract could not read it (broken install,
    missing language data). The caller counts these and gives up."""


def _run(cmd: List[str], data: bytes, deadline: float) -> Optional[bytes]:
    """Run one step with what is left of the read's time budget."""
    timeout = min(STEP_TIMEOUT_SEC, deadline - time.monotonic())
    if timeout <= 0:
        return None
    # One thread: Tesseract otherwise spreads each read over every core
    # (measured 2026-11-28: load 21 on 8 cores with four reads at once).
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    try:
        res = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout, env=env)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    # Exit 0 with no output is an answer (Tesseract found no text: a dark or
    # blank frame), not a failure; callers needing bytes check for empty.
    return res.stdout if res.returncode == 0 else None


def _tail(path: str, floor: int = 0, size: int = TAIL_BYTES) -> Optional[bytes]:
    """The last `size` bytes of the file, never from before `floor` (where the
    current source began); None when less than MIN_NEW_BYTES is there yet."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            end = fh.tell()
            start = max(floor, end - size, 0)
            if end - start < MIN_NEW_BYTES:
                return None
            fh.seek(start)
            return fh.read(end - start)
    except OSError:
        return None


def read_letters(path: str, floor: int = 0, budget: float = BUDGET_SEC) -> Optional[str]:
    """Letters read from the score-bug strips of one recent frame of the
    MPEG-TS file at `path`, using only bytes written after `floor`.

    None when there was nothing to read (too little new data, no decodable
    frame, out of time): not a verdict. Raises OcrFailed when a frame was
    decoded and Tesseract still failed on every strip.
    """
    if not find_executable("tesseract"):
        return None
    deadline = time.monotonic() + budget
    tail = _tail(path, floor)
    if not tail:
        return None
    return _letters(tail, deadline)


def read_segment_letters(data: bytes, budget: float = BUDGET_SEC) -> Optional[str]:
    """As read_letters, for the MPEG-TS bytes of one downloaded segment (a
    backup's, app/quality.sample) instead of the recording's own file."""
    if not data or not find_executable("tesseract"):
        return None
    return _letters(data[-TAIL_BYTES:], time.monotonic() + budget)


def _letters(tail: bytes, deadline: float) -> Optional[str]:
    ffmpeg = find_executable("ffmpeg") or "ffmpeg"
    tesseract = find_executable("tesseract")
    if not tesseract:
        return None
    nice = find_executable("nice")
    prefix = [nice, "-n", "10"] if nice else []
    # The first keyframe in the tail, as one PNG on a pipe: keyframes only are
    # decoded, the format is forced and only the pipe protocol is allowed (the
    # bytes come from a remote stream), and the frame is capped at 1080p.
    frame = _run(prefix + [ffmpeg, "-hide_banner", "-nostdin", "-v", "quiet", "-threads", "1",
                           "-protocol_whitelist", "pipe",
                           "-skip_frame", "nokey", "-f", "mpegts", "-i", "pipe:0",
                           "-an", "-sn", "-dn", "-frames:v", "1",
                           "-vf", "scale='min(iw,1920)':-2",
                           "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                 tail, deadline)
    if not frame or len(frame) > MAX_FRAME_BYTES:
        return None
    texts: List[str] = []
    tried = False
    for crop, look in ((c, f) for c in CROPS for f in FILTERS):
        if time.monotonic() >= deadline:
            break
        strip = _run(prefix + [ffmpeg, "-hide_banner", "-nostdin", "-v", "quiet",
                               "-protocol_whitelist", "pipe", "-f", "png_pipe", "-i", "pipe:0",
                               "-vf", f"crop={crop},scale=iw*{UPSCALE}:-1,{look}",
                               "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                     frame, deadline)
        if not strip:
            continue
        tried = True
        out = _run(prefix + [tesseract, "stdin", "stdout", "--psm", "11",
                             "-c", f"tessedit_char_whitelist={LETTERS}"], strip, deadline)
        if out is not None:
            texts.append(out.decode("utf-8", "replace"))
    if not texts:
        if tried and time.monotonic() < deadline:
            raise OcrFailed()
        return None
    # Belt and braces: the whitelist already keeps digits out.
    return re.sub(r"[^A-Z\s]", "", " ".join(texts).upper())
