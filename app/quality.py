#!/usr/bin/env python3
"""
Measure a working stream's real quality, so the best ones fill the slots.

A probe proves a stream plays; it says nothing about how well. For each
working candidate this module:

  1. reads the playlist and, for a master playlist, takes its best variant
     (the one FFmpeg records: highest bandwidth);
  2. downloads three recent segments -- a few seconds of video each, size-
     and time-capped, skipping the newest, which a relay may still be filling
     -- and times the last two, once the connection is warm: seconds of video
     per second of download is the stream's headroom (2.0x = it arrives twice
     as fast as it plays);
  3. runs ffprobe on one segment for the real resolution, frame rate and
     codec. ffprobe reads headers only: no decoding, a few milliseconds of CPU;
  4. decodes 1.5 s of that segment (every third frame, scaled to 540p, one
     thread) through FFmpeg's blockdetect for how blocky the picture is: a
     starved re-encode reads blockier than the broadcast it was made from,
     even at the same resolution and bitrate. About 1 s of one core on a
     desktop (all frames are decoded; only every third is examined), several
     on a Raspberry Pi; under `nice`, and skipped when the ranking budget
     has no room left for it.

Cost per stream: about 2-10 MB of download, typically 2-3 s; the caller
bounds the total (aggregator.RANK_BUDGET_SEC) and abandons a stream that
stalls. Candidates are
measured one at a time: measured together they compete for the same link
and the numbers say more about each other than about the stream (measured
2026-10-19: one stream read 6-11x alone, 1-7x alongside five others). Headroom matters most: a 1080p stream that barely keeps
up stalls and fails over, so a stream under MIN_HEADROOM ranks below every
one that keeps up, whatever its resolution.

Off with PVARR_RANK_STREAMS=0 (metered connections): candidates then keep
page order, as before.
"""

import ipaddress
import json
import os
import re
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import requests

from app import pngwrap, probe
from app.check_deps import find_executable

MIN_HEADROOM = 1.5
SEGMENTS = 3          # recent segments fetched; the first only warms the connection
SEGMENT_MAX_BYTES = 12 * 1024 * 1024    # ~10 s of 8 Mbps video, with margin
SEGMENT_TIMEOUT_SEC = 12                # wall clock per segment
PLAYLIST_TIMEOUT_SEC = 6
FFPROBE_TIMEOUT_SEC = 10
# Picture check (blockdetect). Measured 2026-11-28 on one game: a re-encoded
# relay read 1.44-2.09, the broadcast feed it lost to on resolution 1.30
# (lower is cleaner). Values depend on the content, so streams are compared
# only with each other, at the same moment, never with a fixed number.
PICTURE_SAMPLE_SEC = 1.5
PICTURE_TIMEOUT_SEC = 5
PICTURE_MIN_LEFT_SEC = 1.5     # less than this left in the slot: skip it
PICTURE_MARGIN = 0.20          # blockier than the batch's best by more: "soft"
SETUP_ALLOWANCE_SEC = 1.0   # DNS + TCP + TLS + first byte, paid on the warm-up segment
MIN_VIDEO_KBPS = 100    # below this it is not a video feed, whatever it sniffs as

_EXTINF_RE = re.compile(r"^#EXTINF:\s*([0-9.]+)")
_BYTERANGE_RE = re.compile(r"^#EXT-X-BYTERANGE:\s*(\d+)(?:@(\d+))?")
_GENERIC_PATH_RE = re.compile(
    r"(?:/(?:hls|live|stream|streams|tv|video|media|playlist))*"
    r"/(?:index|playlist|master|chunklist|mono|stream|live|video)[\w-]*\.m3u8?")


def enabled() -> bool:
    return os.environ.get("PVARR_RANK_STREAMS", "1").strip().lower() not in ("0", "false", "no", "off")


def _best_variant(variants: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The variant FFmpeg records by default: the highest bandwidth."""
    usable = [v for v in variants if v.get("url")]
    if not usable:
        return None
    return max(usable, key=lambda v: (v.get("bandwidth") or 0, _height(v.get("resolution"))))


def _height(resolution: Optional[str]) -> int:
    m = re.match(r"^\d+x(\d+)$", resolution or "")
    return int(m.group(1)) if m else 0


def _segments(body: bytes, base: str) -> List[Tuple[str, float, Optional[Tuple[int, int]]]]:
    """(url, seconds, byte range) for every segment in a media playlist, in order.

    The range is (first, last) inclusive from EXT-X-BYTERANGE, or None for a
    whole file. Some sources pack each segment at an offset inside a larger
    file (an image, say): only the range is video, so a whole-file fetch would
    sniff as the wrapper. A range without "@offset" continues where the
    previous range of the same file ended (RFC 8216 4.3.2.2).
    """
    out: List[Tuple[str, float, Optional[Tuple[int, int]]]] = []
    duration: Optional[float] = None
    pending: Optional[Tuple[int, Optional[int]]] = None   # (length, offset)
    next_offset: Dict[str, int] = {}
    for line in body.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        m = _EXTINF_RE.match(line)
        if m:
            try:
                duration = float(m.group(1))
            except ValueError:
                duration = None
            continue
        m = _BYTERANGE_RE.match(line)
        if m:
            pending = (int(m.group(1)), int(m.group(2)) if m.group(2) else None)
            continue
        if line and not line.startswith("#"):
            url = urljoin(base, line)
            rng = None
            if pending and pending[0] > 0:
                start = pending[1] if pending[1] is not None else next_offset.get(url, 0)
                rng = (start, start + pending[0] - 1)
                next_offset[url] = start + pending[0]
            if duration and 0 < duration <= 60:
                out.append((url, duration, rng))
            duration, pending = None, None
    return out


def _looks_like_media(data: bytes) -> bool:
    """MPEG-TS (0x47 sync every 188 bytes, three packets seen), fragmented
    MP4, or ID3-tagged TS/AAC; not an HTML error page served with a 200, nor
    a short body that merely starts with "G"."""
    if len(data) >= 377 and data[0:1] == data[188:189] == data[376:377] == b"\x47":
        return True
    if data[4:8] in (b"ftyp", b"styp", b"moof", b"sidx", b"moov"):
        return True
    return data[:3] == b"ID3"


def _ffprobe(path: str) -> Dict[str, Any]:
    """Resolution, frame rate and codec of a saved segment's first video stream.

    Segment formats only: a "segment" that is really a playlist would
    otherwise be opened as one and could point FFmpeg at local files.
    """
    exe = find_executable("ffprobe") or "ffprobe"
    cmd = [exe, "-v", "error", "-format_whitelist", "mpegts,mov,aac,mp3",
           "-select_streams", "v:0",
           "-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate,codec_name",
           "-of", "json", path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=FFPROBE_TIMEOUT_SEC)
        stream = (json.loads(res.stdout or "{}").get("streams") or [{}])[0]
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {}
    fps = None
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = str(stream.get(key) or "").partition("/")
        try:
            value = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if 0 < value <= 240:
            fps = round(value, 2)
            break
    return {"width": stream.get("width"), "height": stream.get("height"),
            "fps": fps, "codec": stream.get("codec_name")}


_BLOCK_RE = re.compile(r"lavfi\.block=([0-9]+(?:\.[0-9]+)?)")


def _parse_block(text: str) -> Optional[float]:
    """Mean of the per-frame lavfi.block values in FFmpeg's metadata print."""
    values = [float(v) for v in _BLOCK_RE.findall(text or "")]
    values = [v for v in values if v == v and 0 <= v < 1000]   # drop nan / junk
    return round(sum(values) / len(values), 3) if values else None


def _picture(path: str, timeout: float = PICTURE_TIMEOUT_SEC) -> Optional[float]:
    """How blocky a saved segment's picture is (FFmpeg blockdetect, lower is
    cleaner), or None when it cannot be read in time.

    MPEG-TS only, forced: a bare segment of anything else cannot be decoded
    anyway, and a guessed format could open a playlist. Under `nice`, so a
    running recording keeps the CPU first.
    """
    exe = find_executable("ffmpeg") or "ffmpeg"
    cmd = [exe, "-hide_banner", "-nostdin", "-v", "error", "-threads", "1",
           "-t", str(PICTURE_SAMPLE_SEC), "-f", "mpegts", "-i", path, "-an", "-sn", "-dn",
           "-vf", "select=not(mod(n\\,3)),scale=-2:540:flags=fast_bilinear,"
                  "blockdetect,metadata=print:file=-",
           "-f", "null", "-"]
    nice = find_executable("nice")
    if nice:
        cmd = [nice, "-n", "10"] + cmd
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return _parse_block(res.stdout)


def preference(label: str, url: str, keywords: List[str]) -> int:
    """Index of the first preferred-channel keyword in a link's label or URL
    (whole words, any case); len(keywords) when none matches."""
    haystack = f"{label or ''} {url or ''}".lower()
    for n, word in enumerate(keywords):
        if re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", haystack):
            return n
    return len(keywords)


def preferred_channels() -> List[str]:
    """PVARR_PREFERRED_CHANNELS: comma-separated, strongest first."""
    raw = os.environ.get("PVARR_PREFERRED_CHANNELS", "")
    return [w.strip().lower() for w in raw.split(",") if w.strip()][:20]


PREFERRED_FLOOR_ENV = "PVARR_PREFERRED_MIN_HEIGHT"
PREFERRED_FLOOR_DEFAULT = 720


def preferred_floor() -> int:
    """PVARR_PREFERRED_MIN_HEIGHT: the lowest resolution (lines) at which a
    preferred channel still jumps the queue; 0 = any. Default 720."""
    try:
        value = int(float(os.environ.get(PREFERRED_FLOOR_ENV, PREFERRED_FLOOR_DEFAULT)))
    except ValueError:
        value = PREFERRED_FLOOR_DEFAULT
    return max(0, min(value, 2160))


def meets_floor(q: Dict[str, Any], floor: int) -> bool:
    """False only for a stream measured below `floor` lines: a preferred
    channel at 360p must not outrank a 720p60 feed of the same game (field,
    2026-12-03). A stream with no known height keeps its preference."""
    if floor <= 0 or not q:
        return True
    trusted = bool(q.get("measured"))
    height = q.get("height") or (min(q.get("declared_height") or 0, 2160) if trusted else 0)
    return not height or height >= floor


def _reference(values: List[float]) -> Optional[float]:
    """The cleanest value of a tier, unless it is far cleaner than the next
    (by over twice the margin): then it is most likely not the same picture
    (a static "starting soon" card, a slate) and the next one is used."""
    v = sorted(values)
    if len(v) < 2:
        return None     # nothing to compare with
    if v[0] * (1 + 2 * PICTURE_MARGIN) < v[1]:
        return v[1]
    return v[0]


def mark_soft(measured: Dict[int, Dict[str, Any]]) -> None:
    """Flag `soft` on streams blockier than the reference of their headroom
    tier (see _reference) by more than PICTURE_MARGIN. Compared within one
    batch only; a stream whose picture was not checked is never soft."""
    tiers: Dict[int, List[float]] = {}
    for q in measured.values():
        if q.get("block") is not None:
            tiers.setdefault(score(q)[0], []).append(q["block"])
    refs = {tier: _reference(values) for tier, values in tiers.items()}
    for q in measured.values():
        ref = refs.get(score(q)[0]) if q.get("block") is not None else None
        q["soft"] = bool(ref and q["block"] > ref * (1 + PICTURE_MARGIN))


def measure(res: Dict[str, Any], allow_private: bool = True,
            deadline: Optional[float] = None) -> Dict[str, Any]:
    """Quality of one working candidate, from its probe result `res`.

    Never raises: anything that goes wrong yields what was measured so far
    and a `note`. `deadline` (monotonic) stops further downloads.
    """
    out: Dict[str, Any] = {"measured": False, "height": None, "width": None, "fps": None,
                           "codec": None, "kbps": None, "headroom": None,
                           "declared_height": None, "declared_kbps": None, "note": "",
                           "not_video": False, "wrapped": False, "block": None}
    playlist = res.get("m3u8_url") or ""
    if not playlist:
        out["note"] = "no playlist to measure"
        return out
    headers = {"User-Agent": res.get("user_agent") or probe.DEFAULT_USER_AGENT}
    if res.get("referer"):
        headers["Referer"] = res["referer"]
    if res.get("cookie"):
        headers["Cookie"] = res["cookie"]
    plain = probe.NoPrivateRedirects(requests.Session())
    fetcher = (probe._browser_tls_session() if res.get("impersonate") else None) or plain

    def safe(url: str) -> bool:
        return allow_private or not probe.is_private_url(url)

    try:
        variant = _best_variant(res.get("variants") or [])
        if variant:
            out["declared_height"] = _height(variant.get("resolution")) or None
            if variant.get("bandwidth"):
                out["declared_kbps"] = round(variant["bandwidth"] / 1000)
            playlist = variant["url"]
        if not safe(playlist):
            out["note"] = "refused: private address"
            return out
        def left() -> float:
            return float("inf") if deadline is None else deadline - time.monotonic()

        resp, body = probe._fetch(fetcher, playlist, headers,
                                  max(0.5, min(PLAYLIST_TIMEOUT_SEC, left() / 2)))
        body = (probe.as_playlist(body) if resp.ok else None) or b""
        if not body:
            out["note"] = f"playlist answered {resp.status_code}"
            return out
        segs = _segments(body, resp.url)[:-1][-SEGMENTS:]   # skip the newest
        if not segs:
            out["note"] = "no segments listed"
            return out

        got_bytes, got_secs, spent, first, too_slow = 0, 0.0, 0.0, b"", False
        warm = None     # (bytes, seconds of video, took) of the warm-up segment
        out_of_time = False
        not_media, media_seen = 0, False
        for n, (url, secs, rng) in enumerate(segs):
            # Each download is cut short at the deadline (probe._fetch stops
            # reading at twice its timeout), so a slow stream is caught in the
            # act rather than abandoned unmeasured.
            half = min(SEGMENT_TIMEOUT_SEC / 2, left() / 2)
            if half < 0.5:
                out_of_time = True
                break
            if not safe(url):
                out["note"] = "refused: private address"
                return out
            # The time a segment may take and still keep up, plus connection
            # set-up on the warm-up.
            allowed = secs / MIN_HEADROOM + (SETUP_ALLOWANCE_SEC if n == 0 else 0.0)
            t0 = time.monotonic()
            try:
                seg_headers = dict(headers, Range=f"bytes={rng[0]}-{rng[1]}") if rng else headers
                r, data = probe._fetch(plain, url, seg_headers, half, max_bytes=SEGMENT_MAX_BYTES)
            except probe._FETCH_ERRORS as exc:
                # One bad segment keeps what the others measured. A stall
                # (Timeout before the headers, ConnectionError mid-body) is too
                # slow only past `allowed`: late in a slot the timeout is short,
                # and a slow first byte there proves nothing.
                out["note"] = f"segment failed: {type(exc).__name__}"
                too_slow = too_slow or time.monotonic() - t0 >= allowed
                continue
            took = time.monotonic() - t0
            if not (r.ok and data):
                out["note"] = f"segment answered {r.status_code}"
                break
            if rng and r.status_code == 200:
                # The server ignored Range and sent the whole file: the video
                # is still at the offset, if it arrived before the size cap.
                data = data[rng[0]:rng[1] + 1]
                if len(data) < min(377, rng[1] - rng[0] + 1):
                    # Cut off (size cap, clock) before the offset: nothing of
                    # the segment arrived, so this says nothing either way.
                    out["note"] = "byte range not reached"
                    continue
            raw_len = len(data)     # as served: what timing and the size cap saw
            if pngwrap.is_wrapped(data):
                # Video packed inside an image; the relay unwraps it for FFmpeg.
                inner = pngwrap.unwrap(data)
                if inner:
                    data = inner
                    out["wrapped"] = True
            if not _looks_like_media(data):
                out["note"] = "segment is not video"
                not_media += 1
                continue        # never credited, whichever segment it is
            media_seen = True
            try:
                length = int(r.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                length = 0
            if rng and r.status_code == 200:
                length = rng[1] - rng[0] + 1    # what was sliced out, not the whole file
            if length and raw_len >= length:
                share = 1.0                     # all of it, even right at the cutoff
            elif length and raw_len >= SEGMENT_MAX_BYTES:
                share = raw_len / length      # cut off by the size cap: only what arrived
            elif length:
                # Cut off by the clock: a short tail that still holds the whole
                # first-byte delay reads far too slow. It may prove the stream
                # too slow (below); otherwise it earns no credit.
                share = 0.0
            elif raw_len >= SEGMENT_MAX_BYTES:
                share = None                    # over the size cap, length unknown
            elif took >= half * 2 - 0.5:
                share = 0.0                     # still arriving when the clock ran out
            else:
                share = 1.0
            if share is not None and share < 1.0 and took >= allowed:
                # Unfinished after the time it may take to keep up (plus
                # connection set-up on the warm-up): too slow.
                too_slow = True
            if not share:
                continue
            if len(data) * 8 / (secs * share) / 1000 < MIN_VIDEO_KBPS:
                # A few hundred bytes "for" seconds of video is no video feed,
                # whatever it sniffs as; timing it would inflate headroom, and
                # ffprobe would read junk.
                out["note"] = "too little data to be video"
                continue
            first = first or data
            if n == 0 and len(segs) > 1:
                warm = (len(data), secs * share, took)
                continue        # connection set-up (DNS, TLS) would skew it
            got_bytes += len(data)
            got_secs += secs * share
            spent += took
        if not got_secs and warm and not too_slow:
            # Only the warm-up fitted in the time (long segments). Its timing
            # includes connection set-up, so it can prove a stream keeps up
            # but not that it does not: below MIN_HEADROOM it stays unknown.
            if warm[2] > 0 and warm[1] / warm[2] >= MIN_HEADROOM:
                got_bytes, got_secs, spent = warm
            else:
                out["note"] = out["note"] or "only a warm-up fitted in the time"
        # Every segment that arrived was something other than video (a real
        # image, an HTML page): FFmpeg cannot record it, so it is not a working
        # stream, however well its playlist and fetches behaved.
        out["not_video"] = bool(not_media and not media_seen)
        if not first and not too_slow:
            out["note"] = out["note"] or ("out of time to measure" if out_of_time else "segment is not video")
            return out
        if got_secs and spent > 0:
            out["kbps"] = round(got_bytes * 8 / got_secs / 1000)
            out["headroom"] = round(got_secs / spent, 2)
            out["measured"] = True
        if too_slow:
            out["headroom"] = min(out["headroom"] or 1.0, 1.0)
            out["measured"] = True
        if out_of_time and not out["measured"]:
            out["note"] = out["note"] or "out of time to measure"
        if first:
            # One temporary copy serves both looks at the segment.
            with tempfile.NamedTemporaryFile(suffix=".ts") as fh:
                fh.write(first)
                fh.flush()
                out.update({k: v for k, v in _ffprobe(fh.name).items() if v})
                # The caller says whether the ranking budget still has room
                # for it (aggregator._measure_all).
                if res.get("_picture", True) and left() >= PICTURE_MIN_LEFT_SEC:
                    out["block"] = _picture(fh.name, min(PICTURE_TIMEOUT_SEC, left()))
    except probe._FETCH_ERRORS as exc:
        out["note"] = f"could not measure: {type(exc).__name__}"
    except Exception as exc:  # measuring is a bonus; it must never sink a pick
        out["note"] = f"could not measure: {type(exc).__name__}"
    finally:
        for session in {id(plain): plain, id(fetcher): fetcher}.values():
            try:
                session.close()
            except Exception:
                pass
    return out


def sample(res: Dict[str, Any], deadline: float, allow_private: bool = True) -> Optional[bytes]:
    """The video of one recent segment of a working candidate (its probe
    result `res`, as for measure), PNG wrapper removed; None when nothing
    usable arrived by `deadline` (monotonic). For the score-bug check on a
    backup (Recorder.check_standby): one download, no timing.
    """
    playlist = res.get("m3u8_url") or ""
    if not playlist:
        return None
    headers = {"User-Agent": res.get("user_agent") or probe.DEFAULT_USER_AGENT}
    if res.get("referer"):
        headers["Referer"] = res["referer"]
    if res.get("cookie"):
        headers["Cookie"] = res["cookie"]
    plain = probe.NoPrivateRedirects(requests.Session())
    fetcher = (probe._browser_tls_session() if res.get("impersonate") else None) or plain

    def half() -> float:
        return min(SEGMENT_TIMEOUT_SEC / 2, (deadline - time.monotonic()) / 2)
    try:
        variant = _best_variant(res.get("variants") or [])
        if variant:
            playlist = variant["url"]
        if not allow_private and probe.is_private_url(playlist):
            return None
        resp, body = probe._fetch(fetcher, playlist, headers, max(0.5, min(PLAYLIST_TIMEOUT_SEC, half())))
        body = (probe.as_playlist(body) if resp.ok else None) or b""
        segs = _segments(body, resp.url)
        if not segs or half() < 0.5:
            return None
        url, _secs, rng = segs[-2] if len(segs) > 1 else segs[-1]   # the newest may be partial
        if not allow_private and probe.is_private_url(url):
            return None
        seg_headers = dict(headers, Range=f"bytes={rng[0]}-{rng[1]}") if rng else headers
        r, data = probe._fetch(plain, url, seg_headers, half(), max_bytes=SEGMENT_MAX_BYTES)
        if not (r.ok and data):
            return None
        if rng and r.status_code == 200:
            data = data[rng[0]:rng[1] + 1]
        if pngwrap.is_wrapped(data):
            data = pngwrap.unwrap(data) or b""
        return data if _looks_like_media(data) else None
    except Exception:   # a bonus check: never raises into the monitor thread
        return None
    finally:
        for session in {id(plain): plain, id(fetcher): fetcher}.values():
            try:
                session.close()
            except Exception:
                pass


def carries_id(m3u8_url: str, game_id: str) -> bool:
    """The playlist's path names `game_id` as a whole number (not inside a
    longer run of digits or letters). The query is left out: tokens there
    are random and can contain anything."""
    if not game_id or not m3u8_url:
        return False
    try:
        path = urlsplit(m3u8_url).path
    except ValueError:
        return False
    return re.search(rf"(?<![0-9A-Za-z]){re.escape(game_id)}(?![0-9A-Za-z])", path) is not None


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def source_key(m3u8_url: str) -> str:
    """Which real feed a playlist is, ignoring the edge server and its token.

    Several sites often relay one origin through numbered edge servers
    (`edge1.cdn.example/hls/abc.m3u8`, `edge4.cdn.example/hls/abc.m3u8?st=...`):
    as failover these are one source, since they die together when the origin
    does. Key = host with its digits removed, plus any port and the path (case
    kept: paths are case-sensitive); the query (tokens, expiry) is dropped.
    An IP address is kept exact. "" when unknown.
    """
    parts = urlsplit(m3u8_url or "")
    try:
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:      # a port that is not a number
        return ""
    if not host:
        return ""
    # A token carried as a path segment (long, letters and digits only)
    # changes per visitor; the stream's own name does not.
    path = re.sub(r"/[A-Za-z0-9_-]{32,}(?=/)", "", parts.path)
    # Only a path naming a specific stream identifies the feed. A generic one
    # ("/live/index.m3u8") on tv1.example and tv2.example says nothing about
    # being the same origin, so then the exact host is kept.
    if not _is_ip(host) and not _GENERIC_PATH_RE.fullmatch(path.lower()):
        host = re.sub(r"\d+", "", host)
    return f"{host}{f':{port}' if port else ''}{path}"


# A run of 5+ digits standing on its own in a playlist path ("/event-123456/",
# "/live/123456.m3u8"); digits inside a token ("aB3k123456x") do not count.
_EVENT_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])(\d{5,})(?![A-Za-z0-9])")
# A number this close to now is an expiry or timestamp, not an event.
_TIMESTAMP_WINDOW_SEC = 30 * 86400


def _looks_like_timestamp(digits: str, now: float) -> bool:
    """A Unix time near now (s, ms or us), or a calendar date (YYYYMMDD):
    both change between visits or across midnight, so neither names an event."""
    if len(digits) == 8:
        year, month, day = int(digits[:4]), int(digits[4:6]), int(digits[6:])
        return 2000 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31
    scale = {9: 1, 10: 1, 13: 1_000, 16: 1_000_000}.get(len(digits))
    return scale is not None and abs(int(digits) / scale - now) < _TIMESTAMP_WINDOW_SEC


def event_number(m3u8_url: str, now: Optional[float] = None) -> Optional[Tuple[str, str]]:
    """(template, number) when a playlist path carries one event number.

    Some providers serve every event from one host with the event's number
    in the path (`cdn1.example/hls/event-123456/index.m3u8`). Two playlists
    with the same template -- host with its digits removed, as source_key()
    does, plus the path with the number replaced by "#" -- but different
    numbers are different events. Only a path with exactly one such number
    counts; a number that reads as a timestamp (a signed URL's expiry) is
    ignored, since it differs on every visit. Generic URL rule, no site list.
    """
    parts = urlsplit(m3u8_url or "")
    host = (parts.hostname or "").lower()
    if not host:
        return None
    now = time.time() if now is None else now
    path = re.sub(r"/[A-Za-z0-9_-]{32,}(?=/)", "", parts.path)
    runs = [m for m in _EVENT_NUMBER_RE.finditer(path)
            if not _looks_like_timestamp(m.group(1), now)]
    if len(runs) != 1:
        return None
    run = runs[0]
    if not _is_ip(host):
        host = re.sub(r"\d+", "", host)
    try:
        port = parts.port
    except ValueError:
        return None
    template = f"{host}{f':{port}' if port else ''}{path[:run.start()]}#{path[run.end():]}"
    return template, run.group(1)


def source_letters(m3u8_urls: List[str]) -> List[str]:
    """A letter per playlist URL naming its real feed (source_key), in order of
    first appearance: mirrors of one origin share a letter. "" where the URL is
    unknown. Past Z the letters run on as AA, AB, ..."""
    letters: Dict[str, str] = {}
    out = []
    for url in m3u8_urls:
        key = source_key(url)
        if not key:
            out.append("")
            continue
        if key not in letters:
            n, name = len(letters), ""
            while True:
                name = chr(ord("A") + n % 26) + name
                n = n // 26 - 1
                if n < 0:
                    break
            letters[key] = name
        out.append(letters[key])
    return out


def diversify(order: List[int], keys: Dict[int, str], slow: Dict[int, bool], pick: int) -> List[int]:
    """Choose `pick` of `order` (best first) so the backups are, where possible,
    different sources from the primary and from each other.

    The primary is always the best. Then: the best stream of each source not
    yet held, among those that keep up; then the same allowing slow ones (a
    slow independent backup beats a fast copy of a feed that is already
    down); then the best of the rest. An unknown key counts as its own source.
    """
    if not order:
        return []
    chosen = [order[0]]
    held = {keys.get(order[0]) or f"?{order[0]}"}
    for allow_slow in (False, True):
        for i in order[1:]:
            if len(chosen) >= pick:
                return chosen
            key = keys.get(i) or f"?{i}"
            if i in chosen or key in held or (slow.get(i) and not allow_slow):
                continue
            chosen.append(i)
            held.add(key)
    for i in order[1:]:
        if len(chosen) >= pick:
            break
        if i not in chosen:
            chosen.append(i)
    return chosen


def score(q: Dict[str, Any], pref: int = 0) -> Tuple:
    """Sort key, best first: keeps up, then the preferred-channel rank
    (`pref`, 0 = strongest), then a clean picture (not `soft`, see
    mark_soft), then real resolution, frame rate, bitrate in 500 kbps steps,
    then headroom. A preferred or clean stream that cannot keep up still
    ranks below every one that does: it would stall.

    Unmeasured streams sit between those that keep up and those that do not:
    nothing is known against them, but nothing proves them good either.
    Bitrate is bucketed because several sites often relay one source: their
    1.7 vs 1.8 Mbps is noise, and the faster delivery should win (measured
    2026-10-19: six relays of one 720p feed, 2.3x to 6.7x real-time).
    """
    headroom = q.get("headroom")
    if headroom is None:
        return (1, pref, 0, 0, 0, 0, 0, 0)   # unknown: nothing to sort on, page order stands
    else:
        tier = 0 if headroom >= MIN_HEADROOM else 2
    # A resolution ffprobe saw beats one the playlist merely claims
    # (RESOLUTION=1x99999 must not outrank a measured 1080p); the claim only
    # orders streams whose delivery was timed but ffprobe could not read, and
    # only within reason. Nothing measured: claims count for nothing, so a
    # failed measurement keeps page order.
    trusted = bool(q.get("measured"))
    height = q.get("height") or 0
    claimed = 0 if height or not trusted else min(q.get("declared_height") or 0, 2160)
    smooth = 1 if (q.get("fps") or 0) >= 48 else 0
    kbps = q.get("kbps") or (min(q.get("declared_kbps") or 0, 50000) if trusted else 0)
    soft = 1 if q.get("soft") else 0
    return (tier, pref, soft, -height, -claimed, -smooth, -(kbps // 500), -(headroom or 0))


def summary(q: Dict[str, Any]) -> str:
    """'1080p60 · 6.1 Mbps · 4.2x real-time', or why it could not be measured."""
    parts = []
    trusted = bool(q.get("measured"))      # claims count only beside a measurement, as in score()
    height = q.get("height") or (min(q.get("declared_height") or 0, 2160) if trusted else 0)
    if height:
        fps = q.get("fps")
        parts.append(f"{height}p{round(fps) if fps and fps >= 48 else ''}")
    kbps = q.get("kbps") or (min(q.get("declared_kbps") or 0, 50000) if trusted else 0)
    if kbps:
        parts.append(f"{kbps / 1000:.1f} Mbps")
    if q.get("headroom") is not None:
        h = q["headroom"]
        parts.append(f"{h:.1f}x real-time" + (" (too slow)" if h < MIN_HEADROOM else ""))
    if q.get("block") is not None:
        parts.append(f"block {q['block']:.2f}" + (" (soft picture)" if q.get("soft") else ""))
    text = " · ".join(parts)
    if q.get("note"):
        text = f"{text} ({q['note']})" if text else q["note"]
    return text
