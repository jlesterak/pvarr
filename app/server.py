#!/usr/bin/env python3
"""
Web Server Backend Module - PVArr
Provides REST API & SSE streaming endpoints for multi-stream failover recording control.
"""

import asyncio
import json
import logging
import math
import os
import time
import shutil
import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, List, Tuple

from fastapi import FastAPI, APIRouter, Request, Form, HTTPException, BackgroundTasks
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import __version__
from app.recorder import (
    DEFAULT_MIN_FREE_GB,
    DEFAULT_MAX_HOURS,
    PROXY_PORT_STRIDE,
    StreamFailoverRecorder,
    safe_stream_url,
)
from app.probe import probe_stream
from app import probe
from app import tags
from app import aggregator
from app import settings
from app.naming import (
    recording_item,
    StorageManager,
    generate_sports_filename,
    media_type_for,
)
from app.cleanup import register_signal_handlers, stop_all
from app import cleanup
from app.tuner import (
    generate_m3u_playlist,
    generate_xmltv_epg,
    generate_discover,
    generate_lineup,
    generate_lineup_status,
    generate_device_xml,
)
from app.notifications import NotificationManager
from app.post_processor import remux_recording
from app.cleanup import _shutdown_timeout
from app.ringbuffer import RingBuffer
from app import commercials
from app import library
from app.sessions import SessionStore, build_record, count_resume, resume_decision
from app import schedules
from app import eventlists
from app import follows
from app.schedules import ScheduleStore
from app.logging_config import configure_logging

configure_logging()
logger = logging.getLogger("PVArrServer")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Stop every active recorder on shutdown.

    The SIGINT/SIGTERM handlers registered below only fire when the signal
    reaches this process's handler. Uvicorn installs its own handlers and
    drives shutdown through the ASGI lifespan, so without this hook a
    `docker stop` or Ctrl-C could return before FFmpeg and hls-proxy children
    were terminated, orphaning them.
    """
    # Captured before the resume: that runs in a worker thread, where there is
    # no running loop, and a resumed recording needs this to queue re-checks.
    global _main_loop
    _main_loop = asyncio.get_running_loop()

    # Reattach to anything that was recording when this process last died.
    # Offloaded: it stats files and may run a remux, and this is the event loop.
    try:
        counts, to_finalise = await asyncio.to_thread(resume_sessions)
        if any(counts.values()):
            logger.info(
                "Session recovery: %s resumed, %s finalising in the background, %s discarded.",
                counts["resumed"], counts["finalised"], counts["discarded"],
            )
        # Not awaited: remux plus commercial detection is minutes to an hour
        # per recording, and the server (and every resume behind it) used to
        # wait for it.
        _finalise_in_background(to_finalise)
    except Exception as exc:
        # A broken session file must never stop the server from booting.
        logger.error("Session recovery failed: %s", exc)

    # One-shot schedules. Started after the resume so a schedule that comes
    # due at boot cannot race a resumed session for a proxy port.
    schedule_task = asyncio.create_task(_schedule_loop())
    follow_task = asyncio.create_task(_follow_loop())

    yield
    # Before the recorders: a schedule must not start a new capture while the
    # existing ones are being torn down. A job cancelled mid-search is put
    # back to `waiting` and simply comes due again at the next boot.
    try:
        follow_task.cancel()
        await asyncio.gather(follow_task, return_exceptions=True)
        await _stop_scheduler(schedule_task)
    except Exception as exc:
        logger.error("Stopping the scheduler failed: %s", exc)
    # Offloaded because stopping reaps FFmpeg (up to 7s each) and then waits for
    # post-processing -- both blocking, and this still runs on the event loop.
    try:
        await asyncio.to_thread(stop_all, active_recorders, _shutdown_timeout(),
                                _mark_interrupted_by_shutdown)
    except Exception as exc:
        logger.error("Error stopping recorders during shutdown: %s", exc)


app = FastAPI(
    title="PVArr - Personal Video Recorder",
    version=__version__,
    lifespan=lifespan,
)

notifier = NotificationManager()
session_store = SessionStore()
schedule_store = ScheduleStore()
list_page_store = eventlists.ListPageStore()
follow_store = follows.FollowStore()
# Settings saved on the dashboard go into the environment before anything
# reads them (app/settings.py).
settings_store = settings.SettingsStore()
settings_store.apply_saved()


BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "app" / "templates"
# Overridable so the container can write to a mounted volume rather than a
# path inside the image layer.
RECORDINGS_DIR = Path(os.environ.get("PVARR_RECORDINGS_DIR") or (BASE_DIR / "recordings"))


def _min_free_gb() -> float:
    """Free-space floor below which recordings abort. 0 disables the guard."""
    raw = os.environ.get("PVARR_MIN_FREE_GB")
    if raw is None:
        return DEFAULT_MIN_FREE_GB
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning("Ignoring invalid PVARR_MIN_FREE_GB=%r", raw)
        return DEFAULT_MIN_FREE_GB


def _max_hours() -> float:
    """Global cap on how long any one recording may run. 0 disables it.

    A per-recording duration overrides this, so the backstop only ever ends a
    capture nobody gave an end to.
    """
    raw = os.environ.get("PVARR_MAX_HOURS")
    if raw is None:
        return DEFAULT_MAX_HOURS
    try:
        return max(0.0, float(raw))
    except ValueError:
        logger.warning("Ignoring invalid PVARR_MAX_HOURS=%r", raw)
        return DEFAULT_MAX_HOURS


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
# Exposed to every template as a Jinja global rather than passed through
# each route's context: the dashboard badge was hardcoded to "v1.0.0" and
# silently disagreed with the shipped version for the whole 0.1.x series.
# A global cannot be forgotten by a route added later.
templates.env.globals["pvarr_version"] = __version__
storage = StorageManager(record_dir=str(RECORDINGS_DIR))

# Active recorder sessions: recording_id -> StreamFailoverRecorder
active_recorders: Dict[str, StreamFailoverRecorder] = {}

# Register SIGINT / SIGTERM handlers for container & process safety
register_signal_handlers(active_recorders,
                         lambda rec_id, recorder: _mark_interrupted_by_shutdown(rec_id, recorder))


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Return a structured error instead of leaking a bare traceback."""
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"status": "error", "detail": "Internal server error"},
    )



_library_warned: Optional[str] = None


def _library() -> tuple:
    """(root, why_not) for the optional organised library. Warns once per problem."""
    global _library_warned
    root, why = library.resolve_library(RECORDINGS_DIR)
    if why and why != _library_warned:
        _library_warned = why
        logger.warning("Library organising is off: %s", why)
    return root, why


def _allowed_library_dirs():
    """Directories the library API may touch.

    RECORDINGS_DIR always, plus anything listed in PVARR_ALLOWED_DIRS
    (os.pathsep-separated). Without this allowlist a caller could pass any
    absolute path as ?dir_path= and read or delete arbitrary files, since
    none of these endpoints are authenticated.
    """
    dirs = [RECORDINGS_DIR.resolve()]
    # The organised library is added automatically: a second env var to forget
    # would leave its files listed but impossible to download or delete.
    lib_root, _ = _library()
    if lib_root:
        dirs.append(lib_root)
    for raw in os.environ.get("PVARR_ALLOWED_DIRS", "").split(os.pathsep):
        if raw.strip():
            try:
                dirs.append(Path(raw.strip()).resolve())
            except Exception:
                pass
    return dirs


def _resolve_library_dir(dir_path: Optional[str]) -> Path:
    """Resolve a caller-supplied dir_path, refusing anything outside the allowlist."""
    if not dir_path:
        return RECORDINGS_DIR.resolve()
    try:
        candidate = Path(dir_path).resolve()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid dir_path")
    for allowed in _allowed_library_dirs():
        if candidate == allowed or allowed in candidate.parents:
            return candidate
    raise HTTPException(
        status_code=403,
        detail="dir_path is outside the permitted recording directories",
    )


_finishing_paths: Dict[Path, str] = {}

# What post-processing is doing, per recording id, for /api/status. Without it
# the dashboard said "System Idle" while a remux or an hour of comskip ran,
# because a finished recorder is no longer running and a boot-finalised one
# has no recorder at all. Written from worker threads; single dict operations
# are atomic under the GIL and readers take a copy.
_post_jobs: Dict[str, Dict[str, Any]] = {}


def _post_step(recording_id: str, path: Any, step: str) -> None:
    """Record that `recording_id` is now at `step` (queued, remuxing, organising, commercials)."""
    _post_jobs[recording_id] = {"id": recording_id, "file": Path(str(path)).name,
                                "step": step, "since": time.time()}


def post_processing_jobs() -> List[Dict[str, Any]]:
    """Recordings still being finished, oldest first."""
    return sorted((dict(j) for j in list(_post_jobs.values())), key=lambda j: j["since"])


def _active_output_paths() -> Dict[Path, str]:
    """Files a live recorder is currently writing to, mapped to session id.

    Both the .ts being captured and the remuxed final path, because a session
    switches between them at completion and either one being removed underneath
    is the same accident.
    """
    # Files being remuxed, organised or scanned for ads. stop() clears
    # is_running before the completion callback runs, so without this a delete
    # or rename sailed through the whole post-processing window.
    paths: Dict[Path, str] = dict(_finishing_paths)
    for rid, rec in list(active_recorders.items()):
        try:
            if not rec.is_running or rec.is_rebroadcast:
                continue
        except Exception:
            continue
        # Per attribute, so one unreadable path does not hide the others. A
        # recorder in a strange state must never break the library; the worst
        # case is that we fail to protect it, which is what we did before.
        for attr in ("output_filepath", "current_filepath", "final_filepath"):
            try:
                value = getattr(rec, attr, None)
                if value:
                    paths[Path(value).resolve()] = rid
            except Exception:
                continue
    return paths


def _refuse_if_recording(path: Path, verb: str) -> None:
    """Block a library operation on a file that is being recorded to.

    Deleting the file underneath an open append handle does not fail and does
    not stop the recording: the writes keep succeeding into an inode with no
    name, the footage is unrecoverable, and the dashboard shows 0 MB because it
    stats the path. On NFS the orphan is visible as a .nfsXXXX file; on a local
    filesystem it is invisible.

    This is not theoretical -- a live recording was lost to a DELETE that
    returned 200 OK while the session kept running.
    """
    try:
        resolved = Path(path).resolve()
    except Exception:
        return
    owner = _active_output_paths().get(resolved)
    if owner:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot {verb} {resolved.name}: recording {owner} is writing "
                "to it right now. Stop the recording first -- it will be "
                "post-processed and released."
            ),
        )


def _safe_filename(filename: str) -> str:
    """Reject any filename carrying a directory component."""
    name = Path(filename).name
    if not name or name in (".", "..") or name != filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
    return name


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    fav_path = BASE_DIR / "app" / "static" / "favicon.svg"
    if fav_path.exists():
        return FileResponse(fav_path, media_type="image/svg+xml")
    return Response(status_code=204)



@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Render single-page management dashboard."""
    recordings_list = _all_recordings()
    active_list = [r.get_status_summary() for r in active_recorders.values()]
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "active_recordings": active_list,
            "library": recordings_list,
            "default_dir": str(RECORDINGS_DIR),
        }
    )



@app.get("/live/playlist.m3u8")
@app.get("/live/playlist.m3u")
async def get_tuner_m3u(request: Request):
    """Return dynamic M3U tuner playlist for IPTV clients (Plex / Emby)."""
    active_sessions = [r.get_status_summary() for r in active_recorders.values()]
    base_url = str(request.base_url)
    m3u_content = generate_m3u_playlist(active_sessions, base_url)
    return Response(content=m3u_content, media_type="application/x-mpegurl")


@app.get("/live/epg.xml")
async def get_tuner_epg():
    """Return XMLTV EPG data for active tuner channels."""
    active_sessions = [r.get_status_summary() for r in active_recorders.values()]
    xml_content = generate_xmltv_epg(active_sessions)
    return Response(content=xml_content, media_type="application/xml")

# --------------------------------------------------------------------------
# HDHomeRun tuner emulation
#
# Plex's Live TV setup probes a device address for these three files before it
# will add a tuner; a 404 on any of them fails the whole flow. The router is
# mounted twice so either `http://host:8999` or `http://host:8999/live` works
# as the device address.
# --------------------------------------------------------------------------
hdhr = APIRouter(tags=["hdhomerun"])


def _hdhr_base_url(request: Request) -> str:
    """The address the client used, minus the file it asked for.

    Derived from the request rather than the app root so the URLs PVArr
    advertises come back to the same mount (and the same host header) the
    media server actually reached us on.
    """
    return str(request.url).split("?")[0].rsplit("/", 1)[0]


def _active_sessions() -> List[dict]:
    return [r.get_status_summary() for r in active_recorders.values()]


@hdhr.get("/discover.json")
async def hdhr_discover(request: Request):
    return JSONResponse(content=generate_discover(_hdhr_base_url(request)))


@hdhr.get("/lineup_status.json")
async def hdhr_lineup_status():
    return JSONResponse(content=generate_lineup_status())


@hdhr.get("/lineup.json")
async def hdhr_lineup(request: Request):
    return JSONResponse(
        content=generate_lineup(_active_sessions(), str(request.base_url))
    )


@hdhr.get("/lineup.post")
@hdhr.post("/lineup.post")
async def hdhr_lineup_post():
    """Channel-scan trigger. PVArr's lineup is always live, so this is a no-op
    that must still answer 200 or Plex reports the scan as failed."""
    return JSONResponse(content={})


@hdhr.get("/device.xml")
async def hdhr_device_xml(request: Request):
    return Response(
        content=generate_device_xml(_hdhr_base_url(request)),
        media_type="application/xml",
    )


app.include_router(hdhr)
app.include_router(hdhr, prefix="/live")


@app.get("/api/status")
async def get_system_status():
    """Return JSON summary of all active recorders."""
    sessions = [r.get_status_summary() for r in active_recorders.values()]
    return {
        # So "what is the test server actually running?" is answerable with curl,
        # without trusting a number rendered in the UI.
        "version": __version__,
        "active_count": len([r for r in active_recorders.values() if r.is_running]),
        "total_sessions": len(sessions),
        "sessions": sessions,
        # Remux, library move and commercial detection still running (or
        # queued at boot) after capture ended. The dashboard is only idle
        # when this and active_count are both empty.
        "post_processing": post_processing_jobs(),
    }


# --- /api/health: the container healthcheck -------------------------------
# /api/status answers 200 while a session sits wedged, so Docker never saw one.
# A session that says "recording" re-checks its own output every
# freeze_timeout_sec (15 s by default) and fails over when bytes stop, so bytes
# that stay frozen for minutes while it still says "recording" mean that watchdog
# itself is stuck. Retrying, waiting and finished sessions don't count. Progress
# is tracked between calls, which the healthcheck makes every 30 s.
def _wedge_seconds() -> float:
    try:
        return max(60.0, float(os.environ.get("PVARR_WEDGE_SEC", "300")))
    except ValueError:
        return 300.0


_health_progress: Dict[str, tuple] = {}  # recording_id -> (bytes_written, unchanged since)


def wedged_sessions(recorders, now: float, progress: Dict[str, tuple], limit: float) -> List[str]:
    """Ids of sessions recording with no new bytes for longer than `limit` seconds. Updates `progress`."""
    wedged = []
    seen = set()
    for rid, r in recorders.items():
        if not (r.is_running and r.status == "recording"):
            continue
        seen.add(rid)
        last = progress.get(rid)
        if last is None or last[0] != r.bytes_written:
            progress[rid] = (r.bytes_written, now)
        elif now - last[1] > limit:
            wedged.append(rid)
    for rid in list(progress):
        if rid not in seen:
            del progress[rid]
    return wedged


@app.get("/api/health")
async def get_health():
    """200 when every recording session is making progress, 503 naming the ones that are wedged."""
    wedged = wedged_sessions(active_recorders, time.time(), _health_progress, _wedge_seconds())
    if wedged:
        return JSONResponse(status_code=503, content={"ok": False, "wedged": wedged})
    health: Dict[str, Any] = {"ok": True, "version": __version__}
    if library.library_root_setting():
        # Informational only: a library problem must not fail the container's
        # healthcheck, since recording still works without it.
        root, why = _library()
        health["library"] = {"enabled": bool(root), "problem": why}
    return health


# Finished sessions are kept so the dashboard can show recent history, but not
# forever: each holds a 500-line log buffer and candidate state.
MAX_FINISHED_SESSIONS = 20


def _prune_finished_sessions() -> None:
    """Drop the oldest finished sessions once we exceed the retention cap.

    Nothing else removes entries, so without this active_recorders grows for
    the life of the process.
    """
    finished = [(rid, r) for rid, r in active_recorders.items() if not r.is_running]
    excess = len(finished) - MAX_FINISHED_SESSIONS
    if excess <= 0:
        return
    finished.sort(key=lambda kv: kv[1].stop_time or 0.0)
    for rid, _ in finished[:excess]:
        active_recorders.pop(rid, None)


def _allocate_proxy_port(base: int = 8090) -> int:
    """Lowest proxy port block not held by any session.

    Deriving this from the total session count made the port climb for the
    life of the process and never reuse a freed one.

    "Held" is running *or* still owning an hls-proxy. stop() clears is_running
    before it tears the proxy down, so with the stop running in a worker thread
    a session started in that window was handed a port whose proxy had not yet
    exited. A proxy that would not die at all keeps its block indefinitely.
    """
    used = {r.base_port for r in active_recorders.values()
            if r.is_running or r.holds_proxy_port}
    port = base
    while port in used:
        # Step by the whole reserved block, not by 2. A session binds
        # base_port + candidate_index, so with three candidates it occupies
        # base .. base+2 -- stepping by 2 handed the next session a base that
        # the previous one's last candidate would bind, and the second proxy
        # then failed to start.
        port += PROXY_PORT_STRIDE
    return port


@app.post("/api/probe")
async def probe_url(url: str = Form(...), referer: Optional[str] = Form(None)):
    """Resolve a pasted URL to a playlist + headers, for the Add Recording form.

    Runs off the event loop: a probe is several sequential HTTP requests to a
    third-party origin and can sit on a timeout for seconds, which would stall
    every other dashboard request if awaited inline.
    """
    if len(url) > 4096:
        raise HTTPException(status_code=400, detail="URL is too long")
    result = await asyncio.to_thread(probe_stream, url.strip(), referer=(referer or None))
    # The page's own title is for the recorder's team-name check only. It can
    # carry a score, and nothing here shows it.
    result.pop("page_title", None)
    return JSONResponse(content=result)


@app.get("/api/tags/leagues")
def tag_leagues(q: str = ""):
    """League suggestions for the Sport box. Offline: a curated list."""
    return JSONResponse({"suggestions": tags.suggest_leagues(q[:64])})


@app.get("/api/tags/teams")
def tag_teams(q: str = "", league: str = ""):
    """Team suggestions from the bundled snapshot -- no network at runtime.

    A plain `def`, so FastAPI runs it in its threadpool: a scan of ~2,400 rows
    is a few milliseconds, which is not nothing on the event loop at one
    request per keystroke.
    """
    return JSONResponse({"suggestions": tags.suggest_teams(q[:64], league[:64])})


_aggregate_lock = asyncio.Lock()
# "scheduled" while a schedule's scan holds the lock, so a refused Find can say
# why rather than leave the operator hunting for the other tab.
_aggregate_holder: Optional[str] = None


@app.post("/api/aggregate")
async def aggregate_url(
    url: str = Form(...),
    cookie: Optional[str] = Form(None),
    user_agent: Optional[str] = Form(None),
):
    """Fetch an event page and return the first three streams that work.

    Off the event loop for the same reason as /api/probe, only more so: this
    is one page fetch plus up to MAX_LINKS probes, bounded at roughly a minute
    of probing (aggregator.PROBE_BUDGET_SEC) plus the page fetch. `cookie` and
    `user_agent` let the operator lend PVArr their own browser session for a
    page that asks for one (e.g. a Cloudflare check): pasted from their own
    browser, used for the event page only.
    """
    for value in (url, cookie or "", user_agent or ""):
        if len(value) > 4096:
            raise HTTPException(status_code=400, detail="Field is too long")
    # One at a time. Each run holds a thread for up to a few minutes, so a few
    # stacked runs (a reloaded tab, a double click) would pile up work. A
    # second request is refused, not queued.
    if _aggregate_lock.locked():
        if _aggregate_holder == "follow":
            raise HTTPException(status_code=429, detail=(
                "Reading the saved pages for followed teams; try again in a minute"))
        if _aggregate_holder == "scheduled":
            raise HTTPException(status_code=429, detail=(
                "A scheduled recording is checking its event page; try again in a minute"))
        if _aggregate_holder == "rescan":
            raise HTTPException(status_code=429, detail=(
                "A running recording is re-checking its event page; try again in a minute"))
        raise HTTPException(status_code=429, detail="Already checking an event page; wait for it to finish")
    async with _aggregate_lock:
        result = await _scan_in_daemon_thread(
            "find", url.strip(), (cookie or "").strip() or None,
            (user_agent or "").strip() or None, fs_retry=True)
    if not (result or {}).get("error"):
        logger.info("Find picks: %s", schedules.describe_picks(result))
    return JSONResponse(content=result)


@app.post("/api/event-info")
async def event_info(
    url: str = Form(...),
    cookie: Optional[str] = Form(None),
    user_agent: Optional[str] = Form(None),
):
    """Read the game(s) a page describes, to fill in the schedule form.

    One page fetch, no stream probing: seconds, or up to a minute when the
    page goes through FlareSolverr. Shares the event-page lock with Find, so
    it never runs alongside a scan. An event page answers `event`; a listing
    page answers `events`.
    """
    for value in (url, cookie or "", user_agent or ""):
        if len(value) > 4096:
            raise HTTPException(status_code=400, detail="Field is too long")
    if _aggregate_lock.locked():
        if _aggregate_holder == "follow":
            raise HTTPException(status_code=429, detail=(
                "Reading the saved pages for followed teams; try again in a minute"))
        if _aggregate_holder == "scheduled":
            raise HTTPException(status_code=429, detail=(
                "A scheduled recording is checking its event page; try again in a minute"))
        raise HTTPException(status_code=429, detail="Already checking an event page; wait for it to finish")
    async with _aggregate_lock:
        result = await _scan_in_daemon_thread(
            "event-info", url.strip(), (cookie or "").strip() or None,
            (user_agent or "").strip() or None, fs_retry=True,
            scan=aggregator.read_event)
    return JSONResponse(content=result)


def buffer_dir() -> Path:
    """Where rebroadcast ring buffers live.

    Under the recordings volume by default, in a dot-directory so it does not
    show up as content. Overridable because a ring takes a steady ~1 MB/s of
    writes per channel and an operator may want that off a spinning library
    disk. Nothing here is kept: the file is deleted when the channel stops.
    """
    override = os.environ.get("PVARR_BUFFER_DIR")
    return Path(override) if override else (RECORDINGS_DIR / ".buffers")


def _default_channel_name(sport: str, team_a: str, team_b: str) -> str:
    """A readable name for a rebroadcast channel in the Plex guide.

    A rebroadcast writes no file, so there is no filename for the guide to
    fall back on -- without this every channel would show as "Channel 1".
    """
    teams = " vs ".join(part for part in (team_a, team_b) if part and part.strip())
    name = teams or (sport or "").strip()
    return name or "PVArr Live"


def _discard_reservation(path) -> None:
    """Remove an output name reserved for a start that never happened.

    get_output_path() claims the name by creating the file, so that two starts
    a second apart cannot be handed the same one. That claim has to be given
    back if the start is then refused -- by the disk-space floor, or by
    anything that fails before the recorder takes ownership. Otherwise every
    rejected attempt leaves a 0-byte .ts behind and burns a slot, so the
    fixture climbs _1, _2, ... and eventually cannot be recorded at all.

    Only ever removes an empty file: if anything has been written, the recorder
    owns it and this is not ours to delete.
    """
    if path is None:
        return
    try:
        if path.stat().st_size == 0:
            path.unlink()
    except OSError:
        # Already gone, or not ours to remove. A leftover 0-byte file is a
        # blemish; failing the request over it would be worse.
        pass


def _finish_recording(record: Dict[str, Any], filepath: str,
                      recorder: Optional[StreamFailoverRecorder] = None) -> Path:
    """Everything that happens to a recording once capture is over.

    One code path for a normal completion and for a recording finalised at
    boot, which used to be two copies that had already drifted (the boot path
    skipped the lost-segment warning and commercial detection). The order is
    deliberate, and each step leaves something a retry can pick up:

      remux -> record the remuxed path (stage="remuxed") -> organise ->
      notify -> commercial detection (stage="commercials") -> forget the session

    With commercial detection off the session is forgotten straight after the
    notification. With it on, the record stays until the marking is done: it
    is up to an hour of work, and a shutdown part-way used to leave a
    recording unmarked for good because nothing remembered it was owed. A
    record that arrives here already at stage="commercials" (from boot) gets
    the marking only -- it is remuxed, filed and announced already.

    A crash after the remux used to leave an .mp4 nobody ever announced,
    because the next boot saw no .ts and discarded the session. Saving the
    remuxed path first lets resume_decision() finalise it instead.
    Organising comes before notify (the Plex scan must see the final path) and
    before comskip (which rewrites the file in place and is 20-40 minutes).
    """
    recording_id = record["id"]
    source = Path(filepath)
    marked = {source.resolve()}
    for p in marked:
        _finishing_paths[p] = recording_id
    try:
        if record.get("stage") == "commercials":
            _post_step(recording_id, source, "commercials")
            _mark_commercials(record, source, recorder)
            return source
        final = source
        if source.suffix.lower() == ".ts":
            _post_step(recording_id, source, "remuxing")
            result = remux_recording(str(source), target_format="mp4", delete_source=True,
                                     title=library.episode_title(record.get("naming") or {}))
            if result.get("status") == "success" and result.get("output_filepath"):
                final = Path(result["output_filepath"])
                _finishing_paths[final.resolve()] = recording_id
                marked.add(final.resolve())
                # Persisted before anything else can fail: the .ts is gone now.
                record["output_filepath"] = str(final)
                record["stage"] = "remuxed"
                session_store.save(record)
        if recorder is not None:
            recorder.final_filepath = final

        _post_step(recording_id, final, "organising")
        final = _organise(record, final, recorder)
        # Protected through commercial detection too, which rewrites it in place.
        _finishing_paths[final.resolve()] = recording_id
        marked.add(final.resolve())

        size = round(final.stat().st_size / (1024 * 1024), 2) if final.exists() else 0
        notifier.notify_recording_finished(
            recording_id, final.name, size,
            segments_lost=getattr(recorder, "segments_lost", 0) if recorder else 0,
            no_data_sec=getattr(recorder, "no_data_sec", 0.0) if recorder else 0.0,
        )
        if not commercials.enabled():
            # Genuinely finished: a later restart must not try to resume it.
            session_store.remove(recording_id)
            return final
        # Finished as a recording, but the marking is still owed. Saved first,
        # so a shutdown or crash during it leaves the next boot something to
        # pick up.
        record["output_filepath"] = str(final)
        record["stage"] = "commercials"
        session_store.save(record)
        _post_step(recording_id, final, "commercials")
        _mark_commercials(record, final, recorder)
        return final
    finally:
        _post_jobs.pop(recording_id, None)
        for p in marked:
            _finishing_paths.pop(p, None)


# A recording whose marking was started this many times without finishing is
# left unmarked. Without a limit, a file that takes the process down during the
# marking would do so again on every boot. A clean stop part-way counts like a
# crash (nothing tells the two apart afterwards), hence three rather than two:
# a nightly power-off and an image update can both land on one recording.
COMMERCIALS_MAX_ATTEMPTS = 3


def _mark_commercials(record: Dict[str, Any], final: Path, recorder: Any = None) -> None:
    """Commercial detection, the last step, and the only one that can be redone.

    It runs last deliberately. It is 20-60 minutes of CPU on a three-hour
    recording, and the file is already remuxed, in the library and announced
    -- so this only ever adds chapters to something the operator can already
    watch. Failure here changes nothing about the recording.

    The session record (stage="commercials") is removed once the marking has
    run to its end, whatever it found. If the process is going away instead,
    the record stays and the next boot runs the marking again from the start.
    Each start is counted in the record first, so a recording that keeps
    being interrupted is given up on rather than retried for ever.
    """
    if recorder is not None:
        # Nothing left that a shutdown should wait for (see stop_all).
        recorder.only_marking = True
    # One detection at a time. Taken before the shutdown check and the attempt
    # count, so a detection queued behind another is neither started after a
    # shutdown began nor counted as interrupted while it only waited.
    with commercials.DETECTION_LOCK:
        _mark_commercials_locked(record, final)


def _mark_commercials_locked(record: Dict[str, Any], final: Path) -> None:
    """_mark_commercials' work, under commercials.DETECTION_LOCK."""
    recording_id = record["id"]
    if cleanup.shutting_down.is_set():
        # The recording finished while the process was already stopping. Not
        # started and not counted: an hour of work has no chance now.
        logger.info("Shutting down: commercial detection on %s is left for the next start.",
                    final.name)
        return
    try:
        attempts = max(0, int(record.get("commercials_attempts") or 0))
    except (TypeError, ValueError, OverflowError):
        attempts = 0
    if attempts >= COMMERCIALS_MAX_ATTEMPTS:
        logger.warning(
            "Commercial detection on %s was interrupted %s times; leaving it unmarked.",
            final.name, attempts)
        session_store.remove(recording_id)
        return
    record["commercials_attempts"] = attempts + 1
    session_store.save(record)
    if attempts:
        logger.info("Commercial detection on %s was interrupted; running it again.", final.name)
    try:
        commercials.discard_stale_chapter_copy(str(final))
        outcome = commercials.process(str(final))
        if outcome.get("ran"):
            logger.info(
                "Commercial detection on %s: %s breaks found (%s from break cards), chapters %s.",
                final.name, outcome["breaks"], outcome.get("card_breaks", 0),
                "written" if outcome["applied"] else "not written",
            )
    except Exception as exc:
        logger.warning("Commercial detection failed for %s: %s", final.name, exc)
    if cleanup.shutting_down.is_set():
        # Rare: a stop usually ends the process before detection returns.
        # If it did return, it may have been cut short, so "no breaks found"
        # proves nothing. Left for the next boot, which runs it again.
        logger.info("Shutting down: commercial detection on %s is left for the next start.",
                    final.name)
        return
    session_store.remove(recording_id)


def _organise(record: Dict[str, Any], final: Path,
              recorder: Optional[StreamFailoverRecorder]) -> Path:
    """Move a finished recording into the library, if one is configured.

    Any failure leaves the file where it is and says why on the session; the
    recording is never lost to a tidiness step.
    """
    if final.suffix.lower() not in (".mp4", ".mkv"):
        return final
    root, why = _library()
    if root is None:
        return final            # off (or unusable -- already warned once)
    # Already organised: a boot-time retry of a crash after the move must not
    # move it again, which would renumber it and leave a gap.
    if record.get("stage") == "organised" or root in final.resolve().parents:
        return final
    try:
        dest = library.organise(final, record.get("naming") or {}, root)
    except Exception as exc:    # any failure: the file stays put, the pipeline goes on
        msg = f"Left {final.name} in recordings; could not organise it: {exc}"
        logger.warning(msg)
        if recorder is not None:
            recorder._log(msg, "WARNING")
        return final
    record["output_filepath"] = str(dest)
    record["stage"] = "organised"
    session_store.save(record)
    if recorder is not None:
        recorder.final_filepath = dest
    return dest


def _launch_session(record: Dict[str, Any], port: int) -> StreamFailoverRecorder:
    """Build a recorder from a session record, persist it, and start it.

    Shared by a fresh start and by a resume at boot, so the two cannot drift
    apart -- a resumed recording must behave identically to a new one, and the
    surest way to guarantee that is for there to be one code path.
    """
    recording_id = record["id"]
    output_filepath = record["output_filepath"]

    ring = None
    if record.get("rebroadcast"):
        ring = RingBuffer(output_filepath)

    def _on_complete(filepath):
        """Post-process first, announce second.

        The notification triggers a Plex/Emby library scan. Firing it before
        the remux meant the scan ran while only the .ts existed and the .mp4
        did not, so Plex indexed a file the remux was about to delete and never
        saw the finished recording until its next scheduled scan. The webhook
        text also quoted the .ts name and its pre-remux size. Remuxing first
        costs nothing extra -- this already runs on the recorder thread, not
        the event loop.

        A shutdown is the exception. The recording is not finished -- the
        container is going away and we intend to resume -- so remuxing here
        would delete the .ts that the resume needs to append to. The session
        record is left in place and the decision is made at boot instead. If
        persistence is unavailable there is nothing to resume from, so the
        remux still runs: better a finished file than an orphaned one.
        """
        if ring is not None:
            # A rebroadcast keeps nothing: there is no file to remux, no
            # library entry to announce, and the ring is deleted outright.
            # Leaving it would put 75 MB of footage nobody asked for on the
            # volume, per channel, forever.
            ring.close()
            if recorder.stop_reason == "shutdown":
                # The record is what brings the channel back at the next boot
                # (resume_decision always resumes a channel); only the
                # footage goes.
                logger.info("Rebroadcast channel %s paused by shutdown; buffer discarded.",
                            recording_id)
                return
            session_store.remove(recording_id)
            logger.info("Rebroadcast channel %s stopped; buffer discarded.", recording_id)
            return

        if recorder.stop_reason == "shutdown" and session_store.enabled:
            logger.info(
                "Session %s interrupted by shutdown; keeping %s for resume.",
                recording_id, Path(filepath).name,
            )
            return

        _finish_recording(record, filepath, recorder)

    def _on_failover(rec_id, next_name):
        notifier.notify_failover_triggered(rec_id, next_name)
        try:
            _maybe_rescan()
        except Exception as exc:    # a re-check must never disturb a failover
            logger.warning("Could not queue an event-page re-check for %s: %s", rec_id, exc)
        # A state transition, and one of the few things worth re-persisting:
        # a resume should reattach to the candidate that was actually working,
        # not start again from the primary that had already failed.
        record["current_candidate_index"] = recorder.current_candidate_index
        session_store.save(record)

    def _maybe_rescan():
        # The loop a failover (on the recorder thread) hands a re-check to.
        loop = _main_loop
        if loop is None or not record.get("event_page"):
            return
        if schedules.rescan_due(recorder.dead_since_rescan(), len(recorder.candidates),
                                recorder.last_rescan_at, time.time(),
                                busy=bool(recorder.rescan_state),
                                blocked=any(c.dns_blocked for c in recorder.candidates)):
            # Claimed here, on the recorder thread, so the next failover does
            # not queue a second check before the first one starts.
            recorder.rescan_state = "checking"
            asyncio.run_coroutine_threadsafe(_rescan_event_page(recording_id, manual=False), loop)

    recorder = StreamFailoverRecorder(
        recording_id=recording_id,
        candidates=record["candidates"],
        output_filepath=output_filepath,
        base_port=port,
        freeze_timeout_sec=record.get("freeze_timeout_sec", 60),
        on_completion_callback=_on_complete,
        on_failover_callback=_on_failover,
        # On its own thread: a recorder raises alerts from its recording and
        # monitor threads (one of them between probing a link and starting
        # FFmpeg), and delivery can take seconds per target on a slow line.
        on_alert_callback=lambda rec_id, title, body: threading.Thread(
            target=notifier.send, args=(title, f"Session: {rec_id}\n{body}"),
            name="pvarr-alert", daemon=True).start(),
        header_overrides=record.get("header_overrides") or {},
        min_free_gb=record.get("min_free_gb", DEFAULT_MIN_FREE_GB),
        ring=ring,
        channel_name=record.get("channel_name") or None,
        end_time=record.get("end_time"),
        expected_teams=((record.get("naming") or {}).get("team_a", ""),
                        (record.get("naming") or {}).get("team_b", "")),
        bug_switch=tags.is_hockey((record.get("naming") or {}).get("sport", "")),
        max_hours=record.get("max_hours", _max_hours()),
    )
    if record.get("started_at"):
        recorder.start_time = record["started_at"]
    recorder.has_event_page = bool(record.get("event_page"))
    # Streams the operator marked as the wrong game stay marked across a
    # restart; the record is JSON on disk, so keep only strings.
    recorder.wrong_sources = {k for k in (record.get("wrong_sources") or [])
                              if isinstance(k, str) and k}

    # Reattach to the candidate that was actually working. _on_failover has
    # been writing this to the record all along, with a comment saying exactly
    # that -- but nothing ever read it back, so every resume restarted from the
    # primary that had already failed and had to walk the list again from
    # scratch. Out-of-range is clamped rather than trusted: the record is JSON
    # on disk and the candidate list can be shorter than it was.
    resume_index = record.get("current_candidate_index") or 0
    try:
        resume_index = int(resume_index)
    except (TypeError, ValueError):
        resume_index = 0
    if 0 < resume_index < len(recorder.candidates):
        recorder.current_candidate_index = resume_index

    # The scheduled game's id (tags.game_id): a feed whose playlist carries it
    # is the right game. From the schedule's scan when it had one, else looked
    # up here on a daemon thread (a manual start, a resume after a restart).
    recorder.game_id = str(record.get("game_id") or "")
    naming = record.get("naming") or {}
    if (not recorder.game_id and not record.get("rebroadcast")
            and naming.get("team_a") and naming.get("team_b")):
        def _find_game() -> None:
            gid = _lookup_game_id(str(naming.get("sport") or ""), str(naming["team_a"]),
                                  str(naming["team_b"]))
            if gid:
                recorder.game_id = gid
                record["game_id"] = gid
        threading.Thread(target=_find_game, name="pvarr-gameid", daemon=True).start()

    session_store.save(record)
    active_recorders[recording_id] = recorder
    # Hung on the recorder rather than kept in a second dict beside
    # active_recorders. What "record this again" needs is what the operator
    # asked for, and that has exactly the recorder's lifetime -- a parallel
    # dict would have to be pruned in lockstep, and the first pop that forgot
    # it would orphan the record silently.
    recorder.session_record = record
    recorder.start_recording()
    return recorder


def _mark_interrupted_by_shutdown(rec_id: str, recorder: Any) -> None:
    """Note on a capturing session's record that a clean shutdown stopped it,
    so the resume at the next boot does not spend one of its attempts.

    Only while it is still capturing: a recorder already finishing has had
    (or is about to have) its record removed, and saving it again would bring
    a finished recording back at the next boot.
    """
    record = getattr(recorder, "session_record", None)
    if not isinstance(record, dict) or record.get("rebroadcast") \
            or getattr(recorder, "is_running", False) is not True \
            or getattr(recorder, "only_marking", False) is True:
        # only_marking: the recording itself is finished (is_running stays
        # true until the completion work returns); there is nothing to resume,
        # and saving here could bring back a record the marking just removed.
        return
    record["interrupted_by"] = "shutdown"
    session_store.save(record)


# The boot finalise thread, kept for the tests.
_boot_finalise_thread: Optional[threading.Thread] = None


def _finalise_in_background(records: List[Dict[str, Any]]) -> Optional[threading.Thread]:
    """Finish the recordings boot decided not to resume, one at a time, on a
    daemon thread, after the server is up.

    Their files are marked as finishing straight away, so the delete and
    rename routes refuse them while they wait their turn. Daemon, not
    asyncio.to_thread: the default executor is joined at exit, and an hour
    of comskip would hold a shutdown. Stopping part-way loses nothing: a
    record is removed only once its file is finished, so the next boot picks
    up what this one did not reach.
    """
    global _boot_finalise_thread
    if not records:
        return None
    marked: List[Path] = []
    for record in records:
        try:
            p = Path(record["output_filepath"]).resolve()
        except (KeyError, OSError, ValueError):
            continue
        _finishing_paths[p] = record.get("id", "?")
        marked.append(p)
        _post_step(record.get("id", "?"), p, "queued")

    def _run() -> None:
        try:
            for record in records:
                rid = record.get("id", "?")
                if cleanup.shutting_down.is_set():
                    logger.info("Shutting down: session %s is left for the next boot to finalise.", rid)
                    _post_jobs.pop(rid, None)
                    continue
                # Checked again: an earlier recording may have taken an hour.
                if not _session_path_allowed(record):
                    logger.warning("Not finalising session %s: its output path is outside the "
                                   "permitted recording directories.", rid)
                    session_store.remove(rid)
                    _post_jobs.pop(rid, None)
                    continue
                _finalise_orphan(record)
        finally:
            for record in records:
                _post_jobs.pop(record.get("id", "?"), None)
            for p in marked:
                _finishing_paths.pop(p, None)

    _boot_finalise_thread = threading.Thread(target=_run, name="pvarr-boot-finalise", daemon=True)
    _boot_finalise_thread.start()
    return _boot_finalise_thread


def _finalise_orphan(record: Dict[str, Any]) -> None:
    """Post-process a recording we are not going to reconnect to.

    The footage is real and worth keeping; only the live capture is over. This
    is the same work _on_complete does, minus the recorder, because there is
    no longer a process to attach one to.
    """
    recording_id = record["id"]
    try:
        final = _finish_recording(record, record["output_filepath"])
        logger.info("Finalised orphaned recording %s as %s", recording_id, final.name)
    except Exception as exc:
        logger.error("Could not finalise orphaned recording %s: %s", recording_id, exc)
    finally:
        # Kept only when a shutdown cut the commercial detection short: the
        # next boot runs that step again.
        if not (record.get("stage") == "commercials" and cleanup.shutting_down.is_set()):
            session_store.remove(recording_id)


def _session_path_allowed(record: Dict[str, Any]) -> bool:
    """A persisted path is trusted only if it sits inside an allowed directory.

    The session file is JSON on disk. Finalising one runs a remux that deletes
    its source, so a record pointing at some other media file must not be
    followed.
    """
    try:
        path = Path(record.get("output_filepath", "")).resolve()
    except (OSError, ValueError):
        return False
    return any(path == d or d in path.parents for d in _allowed_library_dirs())


def resume_sessions() -> Tuple[Dict[str, int], List[Dict[str, Any]]]:
    """Reattach to recordings that were in flight when the process died.

    Runs once at startup. Every record gets one of three fates, decided by
    resume_decision(): reconnect and keep appending to the same .ts, finalise
    it as it stands, or discard it because there is nothing on disk. Resumes
    and discards happen here; the records to finalise are returned for
    _finalise_in_background(), so a remux and an hour of commercial detection
    no longer hold up the server, or a resume queued behind them. Failures
    are contained per-session -- one bad record must not stop the others, and
    must never stop the server booting.
    """
    counts = {"resumed": 0, "finalised": 0, "discarded": 0}
    to_finalise: List[Dict[str, Any]] = []
    for record in session_store.load_all():
        recording_id = record.get("id", "?")
        try:
            if not _session_path_allowed(record):
                logger.warning(
                    "Dropping session %s: its output path is outside the permitted "
                    "recording directories. Nothing was touched.", recording_id)
                session_store.remove(recording_id)
                counts["discarded"] += 1
                continue
            decision = resume_decision(record)
            if decision == "discard":
                logger.info("Discarding session %s: no footage on disk.", recording_id)
                session_store.remove(recording_id)
                counts["discarded"] += 1
                continue
            if decision == "finalise":
                logger.info("Finalising session %s rather than resuming (in the background).",
                            recording_id)
                to_finalise.append(record)
                counts["finalised"] += 1
                continue

            last_write = Path(record["output_filepath"]).stat().st_mtime
            # A clean shutdown's resume is free; _launch_session saves the
            # record (mark cleared) before the recorder starts.
            count_resume(record, last_write)
            record["resumed_at"] = time.time()
            _launch_session(record, _allocate_proxy_port())
            logger.info(
                "Resumed session %s, appending to %s (attempt %s).",
                recording_id, Path(record["output_filepath"]).name,
                record["resume_attempts"],
            )
            counts["resumed"] += 1
        except Exception as exc:
            logger.error("Could not resume session %s: %s", recording_id, exc)
    return counts, to_finalise


def _check_candidate_urls(candidates: List[str]) -> None:
    """Refuse a candidate list the recorder must never be handed. Raises 400."""
    # /api/probe already caps this; start did not, so an arbitrarily large URL
    # could be held in memory and (once sessions are persisted) written to disk.
    for candidate_url in candidates:
        if len(candidate_url) > 4096:
            raise HTTPException(status_code=400, detail="URL is too long")
        # FFmpeg will open file://, concat: and tcp:// just as readily as
        # https://, and the captured bytes are readable back through the
        # stream and download endpoints. Refuse anything that is not a real
        # stream URL here, at the boundary, rather than at the argv list.
        try:
            safe_stream_url(candidate_url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))


def _check_freeze_timeout(freeze_timeout: int) -> None:
    if not 1 <= freeze_timeout <= 600:
        raise HTTPException(
            status_code=400, detail="freeze_timeout must be between 1 and 600 seconds"
        )


def _parse_stream_headers(stream_headers: Optional[str]) -> Dict[str, Dict[str, str]]:
    """Optional per-URL header overrides from the dashboard, keyed by URL.

    {"https://.../x.m3u8": {"referer": "...", "user_agent": "...", "cookie": "..."}}
    Malformed input is ignored rather than fatal -- the recorder probes each
    candidate itself, so these are a hint, not a requirement.
    """
    header_overrides: Dict[str, Dict[str, str]] = {}
    if stream_headers:
        try:
            parsed = json.loads(stream_headers)
            if isinstance(parsed, dict):
                for key, value in parsed.items():
                    if isinstance(value, dict):
                        header_overrides[str(key).strip()] = {
                            field: str(value[field])
                            for field in ("referer", "user_agent", "cookie")
                            if value.get(field)
                        }
        except (ValueError, TypeError):
            logger.warning("Ignoring malformed stream_headers payload")
    return header_overrides


@app.post("/api/recordings/start")
async def start_recording(
    background_tasks: BackgroundTasks,
    sport: str = Form("Sports"),
    team_a: str = Form("TeamA"),
    team_b: str = Form("TeamB"),
    resolution: str = Form("1080p"),
    output_dir: Optional[str] = Form(None),
    url_primary: str = Form(...),
    url_backup1: Optional[str] = Form(None),
    url_backup2: Optional[str] = Form(None),
    freeze_timeout: int = Form(15),
    stream_headers: Optional[str] = Form(None),
    rebroadcast: bool = Form(False),
    channel_name: Optional[str] = Form(None),
    duration_minutes: Optional[float] = Form(None),
    end_time: Optional[float] = Form(None),
    agg_url: Optional[str] = Form(None),
    agg_cookie: Optional[str] = Form(None),
    agg_user_agent: Optional[str] = Form(None),
):
    """Create and start a new failover recording session.

    With `rebroadcast=true` nothing is kept: the stream is captured into a
    bounded ring and served straight to Plex/Emby/Jellyfin as a live channel.
    Failover, freeze detection and the guide entry all work exactly as they
    do for a recording -- only the destination differs.
    """
    recording_id, recorder, output_path = _start_session(
        sport=sport, team_a=team_a, team_b=team_b, resolution=resolution,
        output_dir=output_dir,
        candidates=[url_primary, url_backup1, url_backup2],
        freeze_timeout=freeze_timeout,
        header_overrides=_parse_stream_headers(stream_headers),
        rebroadcast=rebroadcast, channel_name=channel_name,
        duration_minutes=duration_minutes, end_time=end_time,
        event_page=_event_page_from_form(agg_url, agg_cookie, agg_user_agent),
    )

    # Runs in the threadpool after the response is sent. Called inline this
    # would block the event loop for up to 15s (three HTTP calls, timeout=5).
    # The recorder's own name for the candidate, NOT candidates[0]. This
    # argument is called candidate_name and is rendered as "Stream: {value}",
    # but it was being handed the raw primary URL -- so every "recording
    # started" message shipped a fully tokenised stream URL to Discord and
    # Telegram, where it lands in a third party's message history that cannot
    # be expired or deleted.
    background_tasks.add_task(
        notifier.notify_recording_started,
        recording_id, output_path.name, recorder.candidates[0].name,
    )

    return JSONResponse({
        "status": "success",
        "message": f"Started recording session {recording_id}",
        "session": recorder.get_status_summary()
    })


def _event_page_from_form(url: Optional[str], cookie: Optional[str],
                          user_agent: Optional[str]) -> Optional[Dict[str, str]]:
    """The event page a recording's links came from, validated, or None."""
    for value in (url, cookie, user_agent):
        if value and len(value) > 4096:
            raise HTTPException(status_code=400, detail="Field is too long")
    url = (url or "").strip()
    if not url:
        return None
    try:
        url = probe.clean_url(url)
    except probe.ProbeError as exc:
        # The links are what get recorded; a typo in the page box should
        # cost the re-check, not the start.
        logger.warning("Ignoring an unusable event page URL on start: %s", exc)
        return None
    return {"url": url, "cookie": (cookie or "").strip(),
            "user_agent": (user_agent or "").strip()}


def _start_session(
    *,
    sport: str,
    team_a: str,
    team_b: str,
    resolution: str,
    output_dir: Optional[str],
    candidates: List[Optional[str]],
    freeze_timeout: int,
    header_overrides: Dict[str, Dict[str, str]],
    rebroadcast: bool,
    channel_name: Optional[str],
    duration_minutes: Optional[float],
    end_time: Optional[float],
    event_page: Optional[Dict[str, str]] = None,
    game_id: str = "",
):
    """Validate, reserve an output name, and launch one recording.

    The single start path: the Start button and the scheduler both come
    through here, so a scheduled recording cannot drift from a manual one.
    Returns (recording_id, recorder, output_path); refusals raise HTTPException exactly as
    the endpoint reports them. Synchronous and quick (a mkdir, a statvfs, a
    thread start) -- the same work the endpoint always did on the loop.
    """
    candidates = [u for u in candidates if u and u.strip()]
    if not candidates:
        raise HTTPException(status_code=400, detail="At least one candidate stream URL is required")
    _check_candidate_urls(candidates)
    _check_freeze_timeout(freeze_timeout)

    # How long to record. Two spellings because they suit different callers:
    # `duration_minutes` is what a person typing curl or a cron line wants,
    # `end_time` is an absolute epoch and is what the dashboard sends, so the
    # container's timezone never has to agree with the operator's. An absolute
    # end wins if both are given.
    resolved_end: Optional[float] = None
    if end_time is not None:
        if end_time <= time.time():
            raise HTTPException(
                status_code=400, detail="end_time is in the past"
            )
        resolved_end = float(end_time)
    elif duration_minutes is not None:
        # 0 is meaningful: "no cap, ignore the backstop too".
        if duration_minutes < 0 or duration_minutes > 24 * 60:
            raise HTTPException(
                status_code=400,
                detail="duration_minutes must be between 0 and 1440 (24 hours)",
            )
        if duration_minutes > 0:
            resolved_end = time.time() + (duration_minutes * 60.0)

    # An explicit duration overrides the global backstop -- including an
    # explicit 0, which is how an operator says "this one runs until the stream
    # ends, and I know what I am asking for".
    session_max_hours = None if duration_minutes is not None or end_time is not None \
        else _max_hours()

    # output_dir is caller-supplied and gets mkdir'd, so it needs the same
    # containment as the library endpoints -- otherwise it is arbitrary
    # directory creation and file write anywhere the process can reach.
    resolved_output_dir = str(_resolve_library_dir(output_dir)) if output_dir else None

    recording_id = str(uuid.uuid4())[:8]
    if rebroadcast:
        # No recording path: the ring's backing file is the only thing that
        # touches disk, and it is deleted when the channel stops. It still
        # needs a real parent directory, because start_proxy() writes its
        # channels.conf alongside the output path.
        output_path = buffer_dir() / f"{recording_id}.buf"
        try:
            output_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(
                status_code=400, detail=f"Could not prepare buffer directory: {exc}"
            )
    else:
        try:
            output_path = storage.get_output_path(
                sport=sport,
                team_a=team_a,
                team_b=team_b,
                resolution=resolution,
                custom_dir=resolved_output_dir,
            )
        except OSError as exc:
            raise HTTPException(
                status_code=400, detail=f"Could not prepare output directory: {exc}"
            )

    # Everything from here until the recorder exists can still refuse the
    # request, and the output name has already been claimed on disk. Hand it
    # back on any failure rather than leaving a 0-byte file and a burnt slot.
    recorder = None
    reserved = None if rebroadcast else output_path
    try:
        # Fail fast rather than starting a capture that the disk guard will abort
        # moments later -- and rather than being the thing that fills the volume.
        min_free_gb = _min_free_gb()
        if min_free_gb > 0:
            try:
                free_gb = shutil.disk_usage(output_path.parent).free / 1024 ** 3
            except OSError:
                free_gb = None
            if free_gb is not None and free_gb < min_free_gb:
                raise HTTPException(
                    status_code=507,
                    detail=(
                        f"Only {free_gb:.2f} GB free on {output_path.parent}, below "
                        f"the {min_free_gb:.2f} GB floor (PVARR_MIN_FREE_GB). "
                        "Free some space or lower the floor."
                    ),
                )

        _prune_finished_sessions()
        port = _allocate_proxy_port()

        record = build_record(
            recording_id=recording_id,
            candidates=candidates,
            output_filepath=str(output_path),
            started_at=time.time(),
            header_overrides=header_overrides,
            freeze_timeout_sec=freeze_timeout,
            min_free_gb=min_free_gb,
            rebroadcast=rebroadcast,
            channel_name=(channel_name or "").strip()
            or _default_channel_name(sport, team_a, team_b),
            end_time=resolved_end,
            max_hours=session_max_hours,
            event_page=event_page,
            naming={
                # str() is not decoration. SessionStore.save() catches TypeError
                # from json.dump and responds by disabling persistence for the
                # entire process -- every in-flight recording silently loses its
                # ability to resume. One Path object in here would do it.
                "sport": str(sport),
                "team_a": str(team_a),
                "team_b": str(team_b),
                "resolution": str(resolution),
                "output_dir": str(resolved_output_dir or ""),
            },
        )
        if game_id:
            record["game_id"] = str(game_id)
        recorder = _launch_session(record, port)
    finally:
        if recorder is None:
            _discard_reservation(reserved)
    return recording_id, recorder, output_path


# --------------------------------------------------------------------------
# One-shot schedules: at a start time, check an event page and record.
# The store and the pure decisions are in app/schedules.py; this is the HTTP
# surface and the loop that drives it.
# --------------------------------------------------------------------------

# Set by the loop when it starts (not at import: an asyncio.Event binds to the
# first loop that waits on it, and the test suite runs several).
_schedule_wake: Optional[asyncio.Event] = None
# job id -> the task acting on it. The in-flight guard: a job with a task here
# is not picked up again by the next tick.
_schedule_tasks: Dict[str, "asyncio.Task"] = {}


def _wake_scheduler() -> None:
    """Check now rather than at the next tick -- a start time of "now" should not wait 15 s."""
    if _schedule_wake is not None:
        _schedule_wake.set()


def _schedule_label(job: Dict[str, Any]) -> str:
    """Team names, never a URL, so safe for a notification. A followed game's
    names come from a page: canonical when the team list knows them, else
    cut down by follows.clean_name."""
    teams = " vs ".join(p for p in (job.get("team_a"), job.get("team_b")) if p)
    return teams or job.get("sport") or f"schedule {job.get('id')}"


async def _notify(title: str, body: str) -> None:
    # Off the loop: Apprise is blocking HTTP with a timeout per target.
    try:
        await asyncio.to_thread(notifier.send, title, body)
    except Exception as exc:
        logger.warning("Schedule notification failed: %s", exc)


def _volume(directory: Path, seen: Dict[Path, Optional[Tuple[int, int, str]]]
            ) -> Optional[Tuple[int, int, str]]:
    """(device, free bytes, directory as shown) for where a recording would
    land, or None when it cannot be read. A directory that does not exist yet
    is created at start, so its nearest existing parent answers for it."""
    if directory not in seen:
        try:
            probe_dir = directory
            while not probe_dir.exists() and probe_dir != probe_dir.parent:
                probe_dir = probe_dir.parent
            seen[directory] = (os.stat(probe_dir).st_dev,
                               shutil.disk_usage(probe_dir).free, str(directory))
        except OSError:
            seen[directory] = None
    return seen[directory]


def _schedule_disk_warnings(now: Optional[float] = None,
                            jobs: Optional[List[Dict[str, Any]]] = None,
                            recorders: Optional[List[Any]] = None) -> Dict[str, str]:
    """job id -> schedules.disk_warning() for every live job the volume looks
    too small for. Read fresh on every call (a few statvfs), never stored, so
    the badge goes away as soon as space is freed. Blocking: the server calls
    it through _disk_warnings(), which passes `jobs` and `recorders` as they
    were on the event loop. With no job to warn about the disk is not read.

    A job is costed with everything that writes to its volume before it: the
    recordings running now (time left x their measured rate) and the live
    jobs that start earlier. Rebroadcast jobs write no recording. An estimate
    must never break the schedule list, so anything unreadable is left out.
    """
    now = time.time() if now is None else now
    jobs = [j for j in (schedule_store.all() if jobs is None else jobs)   # soonest first
            if j.get("state") in (schedules.WAITING, schedules.SEARCHING)
            and not j.get("rebroadcast")]
    if not jobs:
        return {}
    floor = int(_min_free_gb() * 1024 ** 3)
    seen: Dict[Path, Optional[Tuple[int, int, str]]] = {}
    need: Dict[int, int] = {}      # device -> bytes still to be written before/with this job
    writers: Dict[int, int] = {}   # device -> how many recordings that is
    for recorder in (list(active_recorders.values()) if recorders is None else recorders):
        try:
            if not recorder.is_running or recorder.is_rebroadcast:
                continue
            left = recorder.seconds_remaining()
            if not left or left <= 0:   # no end set, or past it: nothing to count
                continue
            volume = _volume(Path(recorder.output_filepath).parent, seen)
            if volume is None:
                continue
            rate = recorder.rate_mbps() or schedules.ASSUMED_MBPS
            need[volume[0]] = need.get(volume[0], 0) + schedules.expected_bytes(left, rate)
            writers[volume[0]] = writers.get(volume[0], 0) + 1
        except Exception:
            continue
    out: Dict[str, str] = {}
    dirs: Dict[str, Path] = {}
    for job in jobs:
        try:
            wanted = str(job.get("output_dir") or "")
            if wanted not in dirs:
                dirs[wanted] = _resolve_library_dir(wanted or None)
            volume = _volume(dirs[wanted], seen)
            length = float(job["end_time"]) - max(float(job["start_at"]), now)
        except (HTTPException, KeyError, TypeError, ValueError):
            continue
        if volume is None or length <= 0:   # a window already closed writes nothing
            continue
        device, free, where = volume
        need[device] = need.get(device, 0) + schedules.expected_bytes(length)
        text = schedules.disk_warning(need[device], floor, free, where, writers.get(device, 0))
        writers[device] = writers.get(device, 0) + 1
        if text:
            out[str(job["id"])] = text
    return out


# How long a request waits for the disk before it answers without warnings.
DISK_READ_TIMEOUT_SEC = 2.0
_disk_read: Optional["asyncio.Future"] = None


async def _disk_warnings(now: Optional[float] = None) -> Dict[str, str]:
    """_schedule_disk_warnings() without the event loop waiting on the disk.

    The dashboard asks every 3 s, and statvfs on a network mount that has gone
    away can block for minutes: read inline it would freeze every request and
    the scheduler with it. So the read runs on a thread, one at a time, and a
    the caller that started it waits DISK_READ_TIMEOUT_SEC at most. While a
    read is stuck every other caller gets no warnings at once (never a second
    stuck thread, and the scheduler is not held up before a start); the list
    itself always answers. A daemon thread, not asyncio.to_thread: the default
    executor's threads are joined when the interpreter exits, so a read stuck
    on a dead mount would hold a container stop until Docker killed it.
    """
    global _disk_read
    loop = asyncio.get_running_loop()
    if _disk_read is not None and not _disk_read.done() and _disk_read.get_loop() is loop:
        return {}   # a read is already stuck: its first caller did the waiting
    task = _disk_read = loop.create_future()
    task.add_done_callback(lambda t: t.cancelled() or t.exception())   # never "never retrieved"
    jobs, recorders = schedule_store.all(), list(active_recorders.values())

    def _deliver(setter, value):
        if not task.done():
            setter(value)

    def _read():
        try:
            outcome, setter = _schedule_disk_warnings(now, jobs, recorders), task.set_result
        except BaseException as exc:
            outcome, setter = exc, task.set_exception
        try:
            loop.call_soon_threadsafe(_deliver, setter, outcome)
        except RuntimeError:
            pass  # loop already closed: shutting down, nobody is waiting

    threading.Thread(target=_read, name="pvarr-disk-read", daemon=True).start()
    await asyncio.wait({task}, timeout=DISK_READ_TIMEOUT_SEC)
    if not task.done():
        logger.warning("Low-disk check: the recording volume did not answer in %g s; "
                       "no disk warnings until it does.", DISK_READ_TIMEOUT_SEC)
        return {}
    try:
        return task.result()
    except Exception as exc:   # an estimate must never break the schedule list
        logger.debug("Low-disk check failed: %s", exc)
        return {}


def _schedule_view(job: Dict[str, Any], warnings: Dict[str, str]) -> Dict[str, Any]:
    return dict(schedules.public_view(job), disk_warning=warnings.get(str(job["id"])))


@app.get("/api/schedules")
async def list_schedules():
    """Every scheduled job, soonest first. Cookies are withheld, as everywhere."""
    warnings = await _disk_warnings()
    return {"schedules": [_schedule_view(j, warnings) for j in schedule_store.all()]}


@app.post("/api/schedules")
async def create_schedule(
    start_at: float = Form(...),
    end_time: float = Form(...),
    agg_url: Optional[str] = Form(None),
    agg_cookie: Optional[str] = Form(None),
    agg_user_agent: Optional[str] = Form(None),
    sport: str = Form("Sports"),
    team_a: str = Form("TeamA"),
    team_b: str = Form("TeamB"),
    resolution: str = Form("1080p"),
    output_dir: Optional[str] = Form(None),
    url_primary: Optional[str] = Form(None),
    url_backup1: Optional[str] = Form(None),
    url_backup2: Optional[str] = Form(None),
    freeze_timeout: int = Form(15),
    stream_headers: Optional[str] = Form(None),
    rebroadcast: bool = Form(False),
    channel_name: Optional[str] = Form(None),
):
    """Schedule one recording: at `start_at`, find streams and record until `end_time`.

    Both times are absolute epochs, as the dashboard sends for end_time, so
    the container's timezone never matters. Validated with the same rules as
    an immediate start, so a schedule cannot hold anything a start would
    refuse -- and the start re-checks everything when it happens.
    """
    job = _add_schedule(
        start_at=start_at, end_time=end_time, agg_url=agg_url, agg_cookie=agg_cookie,
        agg_user_agent=agg_user_agent, sport=sport, team_a=team_a, team_b=team_b,
        resolution=resolution, output_dir=output_dir, url_primary=url_primary,
        url_backup1=url_backup1, url_backup2=url_backup2, freeze_timeout=freeze_timeout,
        stream_headers=stream_headers, rebroadcast=rebroadcast, channel_name=channel_name)
    # False when /config is not writable: the job runs, but a restart loses it.
    # `disk_warning` is set when the volume looks too small for it; the job is
    # kept all the same (the operator has until the start to make room).
    return {"status": "success", "schedule": _schedule_view(job, await _disk_warnings()),
            "persistent": schedule_store.enabled}


def _add_schedule(
    start_at: float, end_time: float, agg_url: Optional[str] = None,
    agg_cookie: Optional[str] = None, agg_user_agent: Optional[str] = None,
    sport: str = "Sports", team_a: str = "TeamA", team_b: str = "TeamB",
    resolution: str = "1080p", output_dir: Optional[str] = None,
    url_primary: Optional[str] = None, url_backup1: Optional[str] = None,
    url_backup2: Optional[str] = None, freeze_timeout: int = 15,
    stream_headers: Optional[str] = None, rebroadcast: bool = False,
    channel_name: Optional[str] = None, followed: bool = False,
) -> Dict[str, Any]:
    """Validate and store one schedule; HTTPException on bad input. Shared by
    the route and the followed-teams pass, so both obey the same rules."""
    for value in (agg_url, agg_cookie, agg_user_agent, sport, team_a, team_b, resolution,
                  output_dir, url_primary, url_backup1, url_backup2, stream_headers,
                  channel_name):
        if value and len(value) > 4096:
            raise HTTPException(status_code=400, detail="Field is too long")

    if schedules.live_count(schedule_store.jobs.values()) >= schedules.MAX_LIVE_JOBS:
        raise HTTPException(status_code=429, detail=(
            f"{schedules.MAX_LIVE_JOBS} schedules are already waiting; cancel one first"))

    now = time.time()
    if not (math.isfinite(start_at) and math.isfinite(end_time)):
        raise HTTPException(status_code=400, detail="start_at and end_time must be epoch seconds")
    if start_at < now - schedules.PAST_GRACE_SEC:
        raise HTTPException(status_code=400, detail="start_at is in the past")
    if start_at > now + schedules.MAX_AHEAD_SEC:
        raise HTTPException(status_code=400, detail="start_at is more than 30 days ahead")
    if end_time <= start_at:
        raise HTTPException(status_code=400, detail="end_time must be after start_at")
    if end_time - start_at > schedules.MAX_WINDOW_SEC:
        raise HTTPException(status_code=400, detail="A scheduled window can be at most 24 hours")

    agg = (agg_url or "").strip()
    if agg:
        try:
            agg = probe.clean_url(agg)
        except probe.ProbeError as exc:
            raise HTTPException(status_code=400, detail=f"Aggregator URL: {exc}")
    manual = [(u or "").strip() for u in (url_primary, url_backup1, url_backup2)]
    _check_candidate_urls([u for u in manual if u])
    if not agg and not any(manual):
        raise HTTPException(
            status_code=400,
            detail="Give an event page, a stream link, or both",
        )
    _check_freeze_timeout(freeze_timeout)
    if output_dir:
        _resolve_library_dir(output_dir)  # containment check; re-resolved at start

    job = schedules.new_job(
        start_at=float(start_at), end_time=float(end_time),
        agg_url=agg, agg_cookie=(agg_cookie or "").strip(),
        agg_user_agent=(agg_user_agent or "").strip(),
        url_primary=manual[0], url_backup1=manual[1], url_backup2=manual[2],
        stream_headers=_parse_stream_headers(stream_headers),
        sport=str(sport), team_a=str(team_a), team_b=str(team_b),
        resolution=str(resolution), output_dir=str(output_dir or ""),
        freeze_timeout=int(freeze_timeout), rebroadcast=bool(rebroadcast),
        channel_name=str(channel_name or ""), followed=bool(followed),
    )
    schedule_store.add(job)
    logger.info("Scheduled %s (%s)%s, window %.0f s from now.", job["id"],
                _schedule_label(job), " for a followed team" if followed else "", start_at - now)
    _wake_scheduler()
    return job


@app.delete("/api/schedules/{schedule_id}")
async def cancel_schedule(schedule_id: str):
    """Cancel a waiting job, or clear a finished one from the list.

    Never stops a recording: once a schedule has started one, that recording
    is an ordinary session and is stopped from its own card.
    """
    if not schedule_store.remove(schedule_id):
        raise HTTPException(status_code=404, detail="No such schedule")
    return {"status": "success"}


@app.get("/api/event-lists")
async def list_event_lists():
    """Saved list pages for the Events tab, oldest first."""
    return {"pages": list_page_store.all(), "persistent": list_page_store.enabled}


@app.post("/api/event-lists")
async def add_event_list(url: str = Form(...), name: Optional[str] = Form(None)):
    """Save a page that links many games. Saving the same link twice returns
    the page already saved. Nothing is fetched here: the Events tab reads the
    page through /api/event-info, which applies its usual rules."""
    try:
        page = list_page_store.add(url, name or "")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OverflowError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _wake_follows()
    return {"page": page, "persistent": list_page_store.enabled}


# Followed teams (app/follows.py). The last pass, for the Events tab.
_follow_wake: Optional[asyncio.Event] = None
_follow_status: Dict[str, Any] = {"checked_at": None, "scheduled": 0, "message": ""}
# Scheduled scans and Find come first: a pass leaves a page for the next one
# when an event-page check is running or a schedule is due this soon.
FOLLOW_YIELD_SEC = 10 * 60.0
# A pass stops starting page reads after this long (one read behind a
# FlareSolverr challenge can take 4 min) and the next pass carries on from
# the page after the last one read.
FOLLOW_PASS_BUDGET_SEC = 10 * 60.0
# While a recording runs, the loop looks again this often (no reads).
FOLLOW_RECHECK_SEC = 5 * 60.0
FOLLOW_FIRST_PASS_SEC = 10 * 60.0
_follow_next = 0                       # index of the page the next pass starts at
_follow_unreadable: Dict[str, str] = {}   # page id -> last reason, logged on change
_follow_misses: Dict[str, int] = {}       # page id -> failed reads in a row
FOLLOW_MISSES_NOTIFY = 2                  # one miss is often just the network


def _wake_follows() -> None:
    if _follow_wake is not None:
        _follow_wake.set()


@app.get("/api/follows")
async def list_follows():
    return {"teams": follow_store.all(), "persistent": follow_store.enabled,
            "last": _follow_status, "keep_after_min": follows.keep_after_sec() / 60}


@app.post("/api/follows")
async def add_follow(league: str = Form(...), team: str = Form(...)):
    """Follow a team; the next pass (started now) schedules its listed games."""
    if len(league) > 64 or len(team) > 100:
        raise HTTPException(status_code=400, detail="Field is too long")
    try:
        entry = follow_store.add(league, team)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except OverflowError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    _wake_follows()
    return {"team": entry, "persistent": follow_store.enabled}


@app.delete("/api/follows/{follow_id}")
async def remove_follow(follow_id: str):
    """Stop following. Schedules already made stay; cancel them on their own."""
    if not follow_store.remove(follow_id):
        raise HTTPException(status_code=404, detail="No such followed team")
    return {"status": "success"}


def _scan_due_soon(now: float) -> bool:
    """An event-page check is running or due within FOLLOW_YIELD_SEC. A job
    retrying after a miss is due at its next try, not its (past) start."""
    return _aggregate_lock.locked() or any(
        j.get("state") == schedules.SEARCHING
        or (j.get("state") == schedules.WAITING and j.get("agg_url")
            and float(j.get("next_try_at") or j["start_at"]) - now < FOLLOW_YIELD_SEC)
        for j in schedule_store.all())


def _recording_now() -> bool:
    return any(r.is_running for r in list(active_recorders.values()))


def _followed_reader(teams: List[Dict[str, Any]], boards: Dict[tuple, list]):
    """aggregator.read_event, then follows.fill_from_schedule on what it
    listed. Both block, so both run on the scan's daemon thread."""
    def read(*args, **kwargs):
        result = aggregator.read_event(*args, **kwargs)
        if result.get("ok") and result.get("events"):
            result["events"] = follows.fill_from_schedule(result["events"], teams, time.time(), boards)
        return result
    return read


async def _follow_pass() -> Optional[int]:
    """Read the saved list pages and schedule followed teams' games. Returns
    how many schedules were made, or None when a recording is running: page
    reads (FlareSolverr, the browser sidecar) then cost the recording CPU and
    bandwidth, and hold the lock its source re-check needs. Never queues for
    the page lock; stops starting reads after FOLLOW_PASS_BUDGET_SEC."""
    global _aggregate_holder, _follow_next
    teams, pages = follow_store.all(), list_page_store.all()
    if not teams:
        return 0
    if not pages:
        _follow_status.update(checked_at=time.time(), scheduled=0,
                              message="no saved pages to read; add one above")
        return 0
    if _recording_now():
        _follow_status.update(checked_at=time.time(), scheduled=0,
                              message="waiting for the recording to finish before reading pages")
        return None
    began = time.monotonic()
    made: List[Dict[str, Any]] = []
    boards: Dict[tuple, list] = {}        # public schedule answers, one pass
    blind: List[str] = []                 # pages that just reached the notify count
    read = skipped = unread = 0
    first = _follow_next % len(pages)
    for page in pages[first:] + pages[:first]:
        if (cleanup.shutting_down.is_set() or _recording_now()
                or time.monotonic() - began > FOLLOW_PASS_BUDGET_SEC):
            break
        _follow_next = (pages.index(page) + 1) % len(pages)
        if _scan_due_soon(time.time()):
            skipped += 1
            continue
        async with _aggregate_lock:
            _aggregate_holder = "follow"
            try:
                result = await _scan_in_daemon_thread(
                    "follow", page["url"], None, None, fs_retry=True,
                    scan=_followed_reader(teams, boards))
            except Exception as exc:
                result = {"ok": False, "message": str(exc)}
            finally:
                _aggregate_holder = None
        read += 1
        if not result.get("ok"):
            unread += 1
            reason = str(result.get("message") or "no reason given")[:200]
            if _follow_unreadable.get(page["id"]) != reason:   # once per new reason
                logger.info("Followed teams: could not read list page '%s': %s",
                            page.get("name"), reason)
            _follow_unreadable[page["id"]] = reason
            _follow_misses[page["id"]] = _follow_misses.get(page["id"], 0) + 1
            if _follow_misses[page["id"]] == FOLLOW_MISSES_NOTIFY:   # once, until it reads again
                blind.append(str(page.get("name") or page["url"]))
            continue
        _follow_unreadable.pop(page["id"], None)
        _follow_misses.pop(page["id"], None)
        if cleanup.shutting_down.is_set():
            break
        now = time.time()
        jobs = schedule_store.all()
        room = follows.MAX_FOLLOWED_JOBS - sum(
            1 for j in jobs if j.get("followed") and j.get("state") in (schedules.WAITING, schedules.SEARCHING))
        for game in follows.pick(result.get("events") or [], teams, jobs, follow_store.claimed,
                                 now, follows.keep_after_sec(), limit=max(0, room)):
            try:
                job = _add_schedule(start_at=game["start"], end_time=game["end"], agg_url=game["url"],
                                    sport=game["sport"], team_a=game["team_a"],
                                    team_b=game["team_b"], followed=True)
            except HTTPException as exc:
                # Not claimed: a full list (429) has room again on a later pass.
                logger.warning("Followed teams: could not schedule %s vs %s: %s",
                               game["team_a"], game["team_b"], exc.detail)
                continue
            follow_store.claim(game, now)
            follow_store.save()
            made.append(job)
    parts = [f"{len(made)} scheduled"]
    if unread:
        parts.append(f"{unread} page(s) unreadable")
    if skipped or read + skipped < len(pages):
        parts.append(f"{len(pages) - read} page(s) left for the next read")
    _follow_status.update(checked_at=time.time(), scheduled=len(made), message=", ".join(parts))
    logger.info("Followed teams: read %d of %d list page(s), %s.", read, len(pages), ", ".join(parts))
    if made:
        lines = [f"{_schedule_label(j)}: starts "
                 f"{time.strftime('%a %H:%M', time.localtime(float(j['start_at'])))}" for j in made]
        await _notify("PVArr — Followed teams scheduled", "\n".join(lines))
    if blind:
        await _notify("PVArr — Cannot read a followed-teams page",
                      f"{', '.join(blind)}: {FOLLOW_MISSES_NOTIFY} reads in a row failed. Games listed "
                      "only there will not be scheduled until it can be read again.")
    return len(made)


async def _follow_loop() -> None:
    """A pass every follows.PASS_SEC after the last one ends, or when woken
    (a team or page added); every FOLLOW_RECHECK_SEC while a recording keeps
    it from reading. The first waits FOLLOW_FIRST_PASS_SEC after boot, so
    resumed recordings and finalising go first."""
    global _follow_wake
    _follow_wake = asyncio.Event()
    timeout = FOLLOW_FIRST_PASS_SEC
    while True:
        try:
            await asyncio.wait_for(_follow_wake.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        _follow_wake.clear()
        timeout = follows.PASS_SEC
        try:
            if await _follow_pass() is None:
                timeout = FOLLOW_RECHECK_SEC
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Followed-teams pass failed: %s", exc)


@app.get("/api/settings")
async def get_settings():
    """The settings the Settings tab can change, with each value's source
    (`page`, `env` or `default`)."""
    return settings_store.describe()


@app.put("/api/settings")
async def put_settings(request: Request):
    """Change settings: a JSON object of {PVARR_KEY: value}. All or nothing:
    one invalid value refuses the lot (400, per-key messages)."""
    try:
        changes = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Expected a JSON object")
    errors = settings_store.update(changes)
    if errors:
        raise HTTPException(status_code=400, detail={"errors": errors})
    return settings_store.describe()


@app.delete("/api/settings/{key}")
async def reset_setting(key: str):
    """Back to the value from .env, or the built-in default."""
    if not settings_store.reset(key):
        raise HTTPException(status_code=404, detail="No such setting")
    return settings_store.describe()


@app.delete("/api/event-lists/{page_id}")
async def remove_event_list(page_id: str):
    if not list_page_store.remove(page_id):
        raise HTTPException(status_code=404, detail="No such saved page")
    return {"status": "success"}


def _finish_schedule(job: Dict[str, Any], state: str, message: str) -> None:
    # The cookies have done their job (or never will): drop them now rather
    # than leave a live credential on disk for the day the job stays listed.
    # A started recording carries its own copy in its session record.
    job.update(state=state, message=message, finished_at=time.time(), next_try_at=None,
               agg_cookie="", stream_headers={})
    schedule_store.save()


async def _run_due_schedules() -> List["asyncio.Task"]:
    """One pass of the loop: prune, then hand every due job its own task.

    Each job runs as its own task so two games due at 19:00 start together,
    and a job with only manual links is never queued behind another job's
    minute-long page scan. Scans still go one at a time (_aggregate_lock).
    A job with a task in flight is skipped, so a slow scan cannot be started
    twice by the next tick. Returns the tasks started, for tests to await.
    """
    if schedules.prune(schedule_store.jobs, time.time()):
        schedule_store.save()
    started: List[asyncio.Task] = []
    started.extend(await _notify_low_disk(time.time()))
    for job in schedule_store.all():
        job_id = job["id"]
        if job_id in _schedule_tasks:
            continue
        action = schedules.decide(job, time.time())
        if action == "missed":
            if job.get("attempts"):
                message = (f"The window closed without a working stream after "
                           f"{job['attempts']} attempt(s). Last: {job.get('last_reason', '')}")
            else:
                message = "The window closed before PVArr could check it (was PVArr stopped?)."
            _finish_schedule(job, schedules.MISSED, message)
            started.append(_track_schedule_task(job_id, _notify(
                "PVArr — Scheduled recording missed", f"{_schedule_label(job)}: {message}")))
        elif action == "search":
            # Marked before the task first runs, so the list never shows a
            # due job as plain `waiting` while it is queued for the lock.
            job.update(state=schedules.SEARCHING, message="Checking the event page...")
            schedule_store.save()
            started.append(_track_schedule_task(job_id, _run_schedule(job)))
    return started


async def _notify_low_disk(now: float) -> List["asyncio.Task"]:
    """Tell the operator, once per job, that the volume looks too small for a
    recording about to start (schedules.disk_notify_due). The disk is only
    read when some job is inside that window and has not been announced."""
    due = [j for j in schedule_store.all() if schedules.disk_notify_due(j, now)]
    if not due:
        return []
    warnings = await _disk_warnings(now)
    tasks: List[asyncio.Task] = []
    for job in due:
        text = warnings.get(str(job["id"]))
        if not text:
            continue   # asked again next tick: space can still run out before the start
        job["disk_notified"] = True
        logger.warning("Schedule %s (%s): %s", job["id"], _schedule_label(job), text)
        # Its own key: a job's entry in _schedule_tasks is what keeps the
        # loop from starting its scan twice, and this must not hold that up.
        tasks.append(_track_schedule_task(f"{job['id']}:disk", _notify(
            "PVArr — Low disk before a scheduled recording", f"{_schedule_label(job)}: {text}")))
    if tasks:
        schedule_store.save()
    return tasks


def _track_schedule_task(job_id: str, coro) -> "asyncio.Task":
    task = asyncio.create_task(coro)
    _schedule_tasks[job_id] = task

    def _done(t, job_id=job_id):
        if _schedule_tasks.get(job_id) is t:
            del _schedule_tasks[job_id]
    task.add_done_callback(_done)
    return task


def _lookup_game_id(sport: str, team_a: str, team_b: str) -> str:
    """tags.game_id for a game around now, "" on any miss. Blocking (network):
    call it from a worker thread only."""
    try:
        return tags.game_id(sport, team_a, team_b, time.time()) or ""
    except Exception:
        return ""


def _scan_in_daemon_thread(name: str, agg_url: str, cookie: Optional[str],
                           user_agent: Optional[str], fs_retry: bool = False,
                           scan=None, exclude: Iterable[str] = (),
                           start_waiting: bool = False,
                           reject_sources: Iterable[str] = (),
                           wide: bool = False, game_id: str = "",
                           game: Optional[Tuple[str, str, str]] = None) -> "asyncio.Future":
    """Run aggregator.find_streams (or `scan`, same signature) on a daemon
    thread; its result as a Future. `exclude` and `reject_sources` are passed
    on to find_streams. `wide`: the browser look goes as wide as with nothing
    recording (a re-check whose recording has no usable stream left).

    Used by scheduled scans and the manual Find alike. Not asyncio.to_thread: that worker belongs to the default executor, which
    is joined when the interpreter exits, so a stop during a scan waited out
    the whole scan (measured 56 s, past Docker's grace -> SIGKILL). A daemon
    thread is simply abandoned at exit, and `cleanup.shutting_down` stops the
    scan queueing new probes. If the awaiting task is cancelled, the result
    is dropped when it arrives.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    # Nothing recording or rebroadcasting: the browser sidecar may look at
    # more of the page (aggregator._second_stage). Decided as the scan starts
    # and asked again before each page (a recording can start meanwhile);
    # only find_streams takes it. `start_waiting`: a scheduled recording
    # starts on this result, so the wide look is for when nothing works yet.
    def nothing_running() -> bool:
        return not any(r.is_running for r in list(active_recorders.values()))
    idle = scan is None and nothing_running()

    def _deliver(setter, value):
        if not future.done():
            setter(value)

    def _run():
        try:
            extra = {"fs_retry": True} if fs_retry else {}
            if exclude:
                extra["exclude"] = list(exclude)
            if reject_sources:
                extra["reject_sources"] = sorted(reject_sources)
            # The scheduled game's id ranks a link carrying it first. `game`
            # (sport, team A, team B) looks it up here, off the event loop;
            # the result carries it on for the recording.
            gid = game_id
            if not gid and game and scan is None:
                gid = _lookup_game_id(*game)
            if gid:
                extra["game_id"] = gid
            if wide and not idle:
                # Kept wide throughout: the one recording running has no
                # usable stream, so there is no failover to leave a page for.
                extra["idle"] = True
            elif idle:
                extra.update(idle=True, still_idle=nothing_running)
                if start_waiting:
                    extra["start_waiting"] = True
            outcome = (scan or aggregator.find_streams)(
                agg_url, cookie=cookie, user_agent=user_agent,
                abort=cleanup.shutting_down, **extra,
            )
            if gid and isinstance(outcome, dict):
                outcome["game_id"] = gid
            setter = future.set_result
        except BaseException as exc:  # handed to the awaiting task, not lost
            outcome, setter = exc, future.set_exception
        try:
            loop.call_soon_threadsafe(_deliver, setter, outcome)
        except RuntimeError:
            pass  # loop already closed: shutting down, nobody is waiting

    threading.Thread(target=_run, name=f"pvarr-scan-{name}", daemon=True).start()
    return future


# Manual re-checks run as tasks; held here so they are not garbage-collected.
_rescan_tasks: set = set()
# The server's event loop, set in lifespan(). Failovers happen on recorder
# threads and hand automatic re-checks to it.
_main_loop: Optional[asyncio.AbstractEventLoop] = None


async def _rescan_event_page(recording_id: str, manual: bool) -> None:
    """Re-check a running recording's event page and refill its dead slots.

    Queued behind any Find or scheduled scan (one page check at a time). The
    slot being recorded is never touched; see replace_dead_candidates().
    """
    global _aggregate_holder
    recorder = active_recorders.get(recording_id)
    record = getattr(recorder, "session_record", None) if recorder else None
    page = (record or {}).get("event_page")
    if not recorder:
        return
    try:
        if not page:
            return
        if not manual and _aggregate_lock.locked():
            # Not queued: a scheduled start or a Find may be waiting on the
            # same lock, and a flaky recording must not push a kickoff back.
            # last_rescan_at is left alone, so the next failover tries again.
            logger.info("Event-page re-check for %s skipped: another page check is running.",
                        recording_id)
            return
        recorder.rescan_state = "checking"
        recorder.last_rescan_at = time.time()
        recorder._log("Re-checking the event page for fresh links ("
                      + ("requested" if manual else "sources have died") + ")...", "WARN")
        async with _aggregate_lock:
            if not recorder.is_running:
                return
            _aggregate_holder = "rescan"
            try:
                # Skip the links already held: the page's first three working
                # links are usually exactly those, so without this a re-check
                # found "nothing new" while working links sat further down.
                result = await _scan_in_daemon_thread(
                    f"rescan-{recording_id}", page["url"], page.get("cookie") or None,
                    page.get("user_agent") or None,
                    exclude=[c.url for c in recorder.candidates],
                    # Links on a feed marked as the wrong game never count as
                    # found, so the browser look runs for a feed that is not;
                    # and goes wide when every candidate is on such a feed.
                    reject_sources=set(recorder.wrong_sources),
                    wide=recorder.all_candidates_rejected(),
                    game_id=getattr(recorder, "game_id", "") or "")
            finally:
                _aggregate_holder = None
        if (result or {}).get("picked"):
            logger.info("[%s] Re-check picks: %s", recording_id, schedules.describe_picks(result))
        urls = []
        for url in schedules.merge_candidates((result or {}).get("picked") or [], []):
            if len(url) > 4096:
                continue
            try:
                urls.append(safe_stream_url(url))
            except ValueError:
                continue
        if not recorder.is_running:
            return
        # This session's own links are excluded from the scan, so the counts
        # cover the rest of the page.
        counts = aggregator.summary_text((result or {}).get("summary") or {})
        if counts:
            recorder._log(f"Event page re-checked, other links on it: {counts}")
        stuck = aggregator.unresolved_links(result or {})
        if stuck:
            recorder._log("Unresolved links (no playlist found; the player may build it in "
                          "JavaScript): " + ", ".join(stuck))
        # Probe each fresh link again just before it goes in, one at a time
        # and only as many as there are slots to fill: a link that no longer
        # plays is dropped and the failed source keeps its slot, since a
        # source that froze now and then beats one with nothing playable.
        # Off the event loop (the probe is blocking network I/O) and outside
        # the page lock, so a Find or a scheduled scan is not held up.
        need = recorder.slots_to_refill()
        held = {c.url for c in recorder.candidates}
        playable: List[str] = []
        unplayable = 0
        for url in urls:
            if len(playable) >= need or not recorder.is_running:
                break
            if url in held:
                continue
            if await asyncio.to_thread(recorder.fresh_link_plays, url):
                playable.append(url)
            else:
                unplayable += 1
        if not recorder.is_running:
            return
        changed = recorder.replace_dead_candidates(playable)
        if changed:
            record["candidates"] = [c.url for c in recorder.candidates]
            session_store.save(record)
        else:
            if not urls:
                recorder._log("Event page re-checked: no working links on it.", "WARN")
            elif unplayable and not playable:
                recorder._log(f"Event page re-checked: {unplayable} fresh link(s) found, but none "
                              "played when probed again; kept the current links.", "WARN")
            else:
                # Only a source that failed is replaced, never a working one.
                recorder._log(f"Event page re-checked: {len(urls)} working link(s) found, "
                              "but no source has failed since the last check; nothing replaced.")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("Event-page re-check for %s failed: %s", recording_id, exc)
        recorder._log("Event page re-check failed; see the PVArr log for why.", "ERROR")
    finally:
        recorder.rescan_state = ""


@app.post("/api/recordings/{recording_id}/rescan")
async def rescan_event_page(recording_id: str):
    """Re-check the event page this recording came from, now, and refill
    any slot that has failed. Runs in the background; the card log says what
    changed. 400 if it has no event page or is not running, 409 if a check
    for it is already under way."""
    recorder = active_recorders.get(recording_id)
    if not recorder:
        raise HTTPException(status_code=404, detail="Recording session not found")
    if not recorder.is_running:
        raise HTTPException(status_code=400, detail="That recording is not running")
    if not recorder.has_event_page:
        raise HTTPException(status_code=400, detail="That recording was not started from an event page")
    if recorder.rescan_state:
        raise HTTPException(status_code=409, detail="Already re-checking its event page")
    recorder.rescan_state = "checking"
    task = asyncio.create_task(_rescan_event_page(recording_id, manual=True))
    _rescan_tasks.add(task)
    task.add_done_callback(_rescan_tasks.discard)
    return {"status": "checking"}


async def _run_schedule(job: Dict[str, Any]) -> None:
    """Check the event page for one due job and start it, or set a retry."""
    global _aggregate_holder
    job_id = job["id"]
    result: Optional[Dict[str, Any]] = None
    try:
        if job.get("followed") and job.get("agg_url") \
                and await asyncio.to_thread(probe.is_private_url, job["agg_url"]):
            # Its link came from a public list page, so it was public then;
            # one that now resolves into the LAN is not fetched unattended.
            logger.warning("Schedule %s: the followed game's link now points into the local "
                           "network; not checked.", job_id)
            _finish_schedule(job, schedules.FAILED,
                             "The game's link now points into the local network; not checked.")
            return
        if job.get("agg_url"):
            # Waits its turn behind a dashboard Find (or another job's scan)
            # rather than failing on it; a Find during this scan gets 429.
            async with _aggregate_lock:
                if schedule_store.get(job_id) is not job:
                    return  # cancelled while queued
                _aggregate_holder = "scheduled"
                try:
                    result = await _scan_in_daemon_thread(
                        job_id, job["agg_url"], job.get("agg_cookie") or None,
                        job.get("agg_user_agent") or None, start_waiting=True,
                        game=(str(job.get("sport") or ""), str(job.get("team_a") or ""),
                              str(job.get("team_b") or "")))
                finally:
                    _aggregate_holder = None
    except asyncio.CancelledError:
        # Shutdown mid-search: due again next boot.
        if schedule_store.get(job_id) is job:
            job.update(state=schedules.WAITING, message="Interrupted by shutdown; will retry.")
            schedule_store.save()
        raise
    except Exception as exc:
        logger.error("Scheduled event-page check for %s failed: %s", job_id, exc)
        result = {"error": True}

    if schedule_store.get(job_id) is not job:
        logger.info("Schedule %s was cancelled during its event-page check.", job_id)
        return

    if not (result or {}).get("error"):
        logger.info("Schedule %s picks: %s", job_id, schedules.describe_picks(result))
    picks = (result or {}).get("picked") or []
    manual = [job.get("url_primary"), job.get("url_backup1"), job.get("url_backup2")]
    candidates = []
    for url in schedules.merge_candidates(picks, manual):
        # Skipped, not fatal: one bad link from a stranger's page must not
        # fail the job when the others are fine (start would 400 on it).
        if len(url) > 4096:
            logger.warning("Schedule %s: skipping an oversized link.", job_id)
            continue
        try:
            candidates.append(safe_stream_url(url))
        except ValueError:
            logger.warning("Schedule %s: skipping a pick with an unusable URL scheme.", job_id)

    now = time.time()
    if now >= float(job["end_time"]):
        _finish_schedule(job, schedules.MISSED, "The window closed while the page was being checked.")
        await _notify("PVArr — Scheduled recording missed",
                      f"{_schedule_label(job)}: the window closed before a stream was found.")
        return

    if not candidates:
        reason = schedules.miss_reason(result if job.get("agg_url") else None)
        job["attempts"] = int(job.get("attempts") or 0) + 1
        delay = schedules.retry_delay(job["attempts"])
        scanned = result if job.get("agg_url") else None
        job.update(state=schedules.WAITING, last_reason=reason, next_try_at=now + delay,
                   miss_kind=schedules.miss_kind(scanned),
                   fixable=schedules.fixable_links(scanned),
                   message=f"{reason} Retrying in {int(delay // 60)} min, until the end "
                           f"time (attempt {job['attempts']}).")
        first = not job.get("notified_miss")
        job["notified_miss"] = True
        schedule_store.save()
        logger.info("Schedule %s: no stream yet (%s)", job_id, reason)
        if first:
            await _notify(
                "PVArr — Scheduled recording: no stream yet",
                f"{_schedule_label(job)}: {reason} PVArr keeps retrying (every 2 minutes, "
                f"then every 5) until the end time.",
            )
        return

    # SIGTERM arrives well before the lifespan cancels this task (uvicorn
    # drains connections first). A capture started now would only be torn
    # down again, and the job would be lost as `started`; leave it due.
    if cleanup.shutting_down.is_set():
        job.update(state=schedules.WAITING, message="PVArr is shutting down; will start after restart.")
        schedule_store.save()
        return

    # On the loop thread, deliberately: proxy-port allocation and the session
    # registry are only race-free because every start runs here.
    try:
        recording_id, recorder, output_path = _start_session(
            sport=job.get("sport") or "Sports", team_a=job.get("team_a") or "",
            team_b=job.get("team_b") or "", resolution=job.get("resolution") or "1080p",
            output_dir=job.get("output_dir") or None, candidates=candidates,
            freeze_timeout=int(job.get("freeze_timeout") or 15),
            header_overrides=job.get("stream_headers") or {},
            rebroadcast=bool(job.get("rebroadcast")),
            channel_name=job.get("channel_name") or None,
            duration_minutes=None, end_time=float(job["end_time"]),
            event_page=({"url": job["agg_url"], "cookie": job.get("agg_cookie") or "",
                         "user_agent": job.get("agg_user_agent") or ""}
                        if job.get("agg_url") else None),
            game_id=str((result or {}).get("game_id") or ""),
        )
    except HTTPException as exc:
        # A refusal (507 disk floor, bad output dir) is final: retrying would
        # hit the same wall, so the operator is told instead.
        logger.error("Schedule %s could not start: %s", job_id, exc.detail)
        _finish_schedule(job, schedules.FAILED, f"Could not start: {exc.detail}")
        await _notify("PVArr — Scheduled recording failed to start",
                      f"{_schedule_label(job)}: {exc.detail}")
        return
    except Exception:
        # The text of an arbitrary exception can carry a path or a URL; it
        # goes to the log only.
        logger.exception("Schedule %s could not start", job_id)
        detail = "internal error (see the PVArr log)"
        _finish_schedule(job, schedules.FAILED, f"Could not start: {detail}")
        await _notify("PVArr — Scheduled recording failed to start",
                      f"{_schedule_label(job)}: {detail}")
        return

    page_urls = {(p or {}).get("url") for p in picks}
    from_page = sum(1 for c in candidates if c in page_urls)
    job["recording_id"] = recording_id
    _finish_schedule(
        job, schedules.STARTED,
        f"Started recording {recording_id} with {len(candidates)} stream(s) "
        f"({from_page} from the event page).",
    )
    logger.info("Schedule %s started recording %s.", job_id, recording_id)
    # Off the list as soon as it starts (sponsor, 2026-10-08): the recording's
    # own card takes over. Failed and missed jobs stay listed for a day so the
    # reason can be read.
    schedule_store.remove(job_id)
    # The recorder's candidate name, never a URL -- see start_recording.
    try:
        await asyncio.to_thread(notifier.notify_recording_started,
                                recording_id, output_path.name, recorder.candidates[0].name)
    except Exception as exc:
        logger.warning("Schedule notification failed: %s", exc)


async def _schedule_loop() -> None:
    """Tick every TICK_SEC (or when woken). One bad pass never ends the loop."""
    global _schedule_wake
    _schedule_wake = asyncio.Event()
    while True:
        try:
            await _run_due_schedules()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Schedule loop pass failed: %s", exc)
        try:
            await asyncio.wait_for(_schedule_wake.wait(), timeout=schedules.TICK_SEC)
        except asyncio.TimeoutError:
            pass
        _schedule_wake.clear()


async def _stop_scheduler(loop_task: "asyncio.Task") -> None:
    """Cancel the loop, then every job task, and wait for them to unwind."""
    tasks = [loop_task] + list(_schedule_tasks.values())
    for task in tasks:
        task.cancel()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for res in results:
        if isinstance(res, Exception) and not isinstance(res, asyncio.CancelledError):
            logger.error("Scheduler task ended with an error: %s", res)


@app.get("/api/recordings/{recording_id}/config")
async def recording_config(recording_id: str):
    """The inputs that created a session, so the dashboard can offer it again.

    This deliberately pre-fills the start form rather than restarting outright.
    Candidate URLs carry short-lived `st=`/token query parameters -- a few hours
    at best -- so a one-click restart would, for most of a URL's life, fail at
    the probe and lose the operator the time. Showing the URLs first means a
    stale one is pasted over instead.

    Scope is the in-memory sessions only. A finished recording on disk is just
    an .mp4 and carries none of this, so there is nothing to offer for a
    session the process has already forgotten.

    What is NOT returned: the per-candidate cookie. `CandidateStream.to_dict()`
    withholds it from /api/status on purpose -- port 8999 has no authentication,
    and a cookie is a live credential for the operator's account that, unlike a
    stream token, does not expire on its own. `cookie_required` says which slots
    need one re-pasted; the value stays in this process.
    """
    recorder = active_recorders.get(recording_id)
    record = recorder.session_record if recorder else None
    if not record:
        raise HTTPException(
            status_code=404,
            detail=(
                "No stored configuration for that session. PVArr keeps the last "
                f"{MAX_FINISHED_SESSIONS} finished sessions in memory and forgets "
                "them when it restarts."
            ),
        )

    naming = record.get("naming") or {}
    overrides = record.get("header_overrides") or {}
    candidates = list(record.get("candidates") or [])

    # An absolute end_time belongs to the event that has already been and gone.
    # Replaying it into a new session would either cap the recording at a time
    # in the past or, worse, be silently accepted. Offer the length the operator
    # originally asked for instead, measured from whenever they press Start.
    duration_minutes = None
    end_time = record.get("end_time")
    started_at = record.get("started_at")
    if end_time and started_at and end_time > started_at:
        # 1440 is the ceiling /api/recordings/start enforces. An end_time set
        # by API rather than by the dashboard is only checked for being in the
        # future, so it can exceed that -- and a pre-filled form that the
        # server then refuses is worse than a clamped one.
        duration_minutes = min(round((end_time - started_at) / 60.0, 2), 24 * 60)

    headers: Dict[str, Dict[str, str]] = {}
    cookie_required: List[str] = []
    for url in candidates:
        override = overrides.get(url) or {}
        entry = {
            field: override[field]
            for field in ("referer", "user_agent")
            if override.get(field)
        }
        if entry:
            headers[url] = entry
        if override.get("cookie"):
            cookie_required.append(url)

    return {
        "status": "success",
        "source_session": recording_id,
        "config": {
            "sport": naming.get("sport") or "Sports",
            "team_a": naming.get("team_a") or "TeamA",
            "team_b": naming.get("team_b") or "TeamB",
            "resolution": naming.get("resolution") or "1080p",
            "output_dir": naming.get("output_dir") or "",
            "channel_name": record.get("channel_name") or "",
            "rebroadcast": bool(record.get("rebroadcast")),
            "freeze_timeout": record.get("freeze_timeout_sec", 15),
            "duration_minutes": duration_minutes,
            "url_primary": candidates[0] if len(candidates) > 0 else "",
            "url_backup1": candidates[1] if len(candidates) > 1 else "",
            "url_backup2": candidates[2] if len(candidates) > 2 else "",
            "stream_headers": headers,
            "cookie_required": cookie_required,
        },
    }


@app.post("/api/recordings/{recording_id}/stop")
async def stop_recording(recording_id: str):
    """Stop an active recording session."""
    recorder = active_recorders.get(recording_id)
    if not recorder:
        raise HTTPException(status_code=404, detail="Recording session not found")

    # An operator stop genuinely finishes the recording, so _on_complete
    # remuxes and the session record is removed there. Contrast stop_all(),
    # which passes reason="shutdown" precisely so this does not happen.
    #
    # Off the event loop: stop() waits up to ~7s for FFmpeg and hls-proxy to
    # exit, and run inline that froze every other request -- the dashboard,
    # other sessions' log streams, the Plex tuner -- for the duration. The port
    # race this used to open is closed in _allocate_proxy_port().
    await asyncio.to_thread(recorder.stop, reason="operator")
    return {"status": "success", "message": f"Stopped session {recording_id}"}


@app.post("/api/recordings/{recording_id}/end")
async def move_recording_end(
    recording_id: str,
    add_minutes: Optional[float] = Form(None),
    end_time: Optional[float] = Form(None),
):
    """Extend or edit when a running recording stops.

    `add_minutes` counts from the current end (or from now, if that has
    passed or there is none); `end_time` is an exact epoch, as the start form
    sends, and may also shorten. Saved to the session record so a resume after
    a restart keeps the new end.
    """
    recorder = active_recorders.get(recording_id)
    if not recorder:
        raise HTTPException(status_code=404, detail="Recording session not found")
    if not recorder.is_running:
        raise HTTPException(status_code=409, detail="Recording session is not currently running")

    now = time.time()
    if end_time is not None:
        if not math.isfinite(end_time):
            raise HTTPException(status_code=400, detail="end_time must be epoch seconds")
        new_end = float(end_time)
    elif add_minutes is not None:
        if not math.isfinite(add_minutes) or add_minutes <= 0:
            raise HTTPException(status_code=400, detail="add_minutes must be more than 0")
        new_end = max(recorder.deadline() or now, now) + add_minutes * 60.0
    else:
        raise HTTPException(status_code=400, detail="Give add_minutes or end_time")
    if new_end <= now:
        raise HTTPException(status_code=400, detail="The new end time is in the past")
    # Same ceiling as /api/recordings/start's duration_minutes.
    if new_end - now > 24 * 3600:
        raise HTTPException(status_code=400, detail="The new end time is more than 24 hours away")

    recorder.set_end_time(new_end)
    record = getattr(recorder, "session_record", None)
    if record is not None:
        record["end_time"] = new_end
        session_store.save(record)
    return {"status": "success", "ends_at": new_end}


@app.post("/api/recordings/{recording_id}/failover")
async def trigger_failover(recording_id: str, wrong_game: bool = Form(False)):
    """Force switch to the next backup stream candidate.

    With `wrong_game=true` the stream being recorded is also marked as the
    wrong game: it is left now and never used again in this recording, under
    any link that plays the same feed. Allowed on a single-URL session too
    (it then retries, and re-checks the event page, until the window closes).
    """
    recorder = active_recorders.get(recording_id)
    if not recorder:
        raise HTTPException(status_code=404, detail="Recording session not found")

    if not recorder.is_running:
        raise HTTPException(status_code=400, detail="Recording session is not currently running")

    if wrong_game:
        key = recorder.mark_wrong_game()
        if not key:
            raise HTTPException(
                status_code=400,
                detail="The stream being recorded has no known playlist yet; try again in a moment.",
            )
        record = getattr(recorder, "session_record", None)
        if record is not None:
            record["wrong_sources"] = sorted(recorder.wrong_sources)
            session_store.save(record)
        return {"status": "success",
                "message": f"Marked the current stream of {recording_id} as the wrong game"}

    # A single-URL session has nowhere to go: honouring the request would end
    # the recording rather than switch it, and the caller still got a "success".
    # Sessions with several candidates always have a next one now, because the
    # list cycles round to the first.
    if not recorder.has_next_candidate:
        raise HTTPException(
            status_code=400,
            detail=(
                "No backup stream to fail over to: this session was started "
                "with a single URL. Add a backup URL when starting the "
                "recording."
            ),
        )

    recorder.force_failover()
    return {"status": "success", "message": f"Forced failover triggered for {recording_id}"}


@app.post("/api/recordings/{recording_id}/switch")
async def switch_candidate(recording_id: str, candidate: int = Form(...)):
    """Move a running recording to a specific candidate, 1-based.

    Failover only ever moves to the *next* stream, so there was no way back to
    the primary once it recovered -- which is the common case, since the usual
    failure is a token that expires and is reissued minutes later.
    """
    recorder = active_recorders.get(recording_id)
    if not recorder:
        raise HTTPException(status_code=404, detail="Recording session not found")

    if not recorder.is_running:
        raise HTTPException(status_code=400, detail="Recording session is not currently running")

    total = len(recorder.candidates)
    if not 1 <= candidate <= total:
        raise HTTPException(
            status_code=400,
            detail=f"Candidate must be between 1 and {total} for this session",
        )

    if not recorder.switch_to_candidate(candidate - 1):
        raise HTTPException(
            status_code=400,
            detail=f"Already recording candidate {candidate}",
        )

    return {
        "status": "success",
        "message": f"Switching {recording_id} to candidate {candidate}",
    }


@app.get("/api/recordings/{recording_id}/logs")
async def stream_logs(recording_id: str):
    """SSE endpoint for streaming real-time log updates."""
    recorder = active_recorders.get(recording_id)
    if not recorder:
        raise HTTPException(status_code=404, detail="Session not found")

    async def log_generator():
        # A sequence number, not an index. log_history is trimmed to its last
        # LOG_HISTORY_LIMIT lines, so an index into it stops advancing once
        # trimming starts -- the "anything new?" test could then never be true
        # again and the live log view sat frozen for the rest of the session.
        last_seq = 0
        while True:
            lines, last_seq = recorder.logs_since(last_seq)
            for line in lines:
                yield f"data: {json.dumps({'log': line, 'summary': recorder.get_status_summary()})}\n\n"

            if not recorder.is_running and not lines:
                yield f"data: {json.dumps({'log': '[END] Session completed.', 'summary': recorder.get_status_summary()})}\n\n"
                break

            await asyncio.sleep(0.8)

    return StreamingResponse(log_generator(), media_type="text/event-stream")


# How long to keep a tuner client connected while the recorder is running but
# producing nothing. Generous: a failover cycle (freeze timeout, proxy retry,
# candidate switch) can legitimately leave a gap of a minute or so.
STREAM_IDLE_TIMEOUT_SEC = 300


async def _tail_ring(recorder, recording_id: str):
    """Serve a rebroadcast channel from its bounded ring.

    Every viewer reads the same ring at their own absolute offset, so N clients
    still cost exactly one upstream pull -- which is the whole point, since
    re-fetching a session-gated stream per viewer is how an account gets
    throttled.

    A viewer always joins at the live edge. Replaying the buffer would put
    every client a minute behind the event and further behind on every
    reconnect, and this is a live channel, not a recording.

    Nothing here can apply backpressure to the capture thread. A client that
    stops reading is lapped and resynchronises; it never slows the stream down
    for anyone else.
    """
    ring = recorder.ring
    offset = ring.live_offset()
    idle = 0.0
    try:
        while True:
            chunk, offset = await asyncio.to_thread(ring.read, offset, 65536)
            if chunk:
                idle = 0.0
                yield chunk
                continue
            if not recorder.is_running or ring.closed:
                break
            await asyncio.sleep(0.25)
            idle += 0.25
            if idle >= STREAM_IDLE_TIMEOUT_SEC:
                logger.warning(
                    "Rebroadcast stream %s idle for %ss; closing", recording_id, idle
                )
                break
    except asyncio.CancelledError:
        # Client hung up (Plex switching channels). Normal, not an error.
        raise


@app.get("/api/recordings/{recording_id}/stream")
async def stream_recording(recording_id: str, live: bool = False):
    """Serve an in-progress recording as a continuous MPEG-TS feed.

    This is the URL the /live tuner playlist advertises: Plex and Emby open it
    as a live channel and read until the far end stops sending. Because
    failover appends to the same output file, a mid-event switch to a backup
    URL is invisible to the client -- the bytes simply keep arriving.

    By default the feed starts at the beginning of the recording, so a client
    joining late still gets the whole event. Pass ?live=true to join at the
    current write position instead.
    """
    recorder = active_recorders.get(recording_id)
    if not recorder:
        raise HTTPException(status_code=404, detail="Recording session not found")

    if recorder.is_rebroadcast:
        return StreamingResponse(
            _tail_ring(recorder, recording_id), media_type="video/mp2t"
        )

    path = Path(recorder.output_filepath)

    # The file only appears once the first chunk lands.
    for _ in range(100):
        if path.exists():
            break
        if not recorder.is_running:
            raise HTTPException(status_code=404, detail="Recording produced no data")
        await asyncio.sleep(0.1)
    else:
        raise HTTPException(
            status_code=503, detail="Recording has not started producing data yet"
        )

    async def tail():
        handle = await asyncio.to_thread(open, path, "rb")
        try:
            if live:
                await asyncio.to_thread(handle.seek, 0, os.SEEK_END)
            idle = 0.0
            while True:
                chunk = await asyncio.to_thread(handle.read, 65536)
                if chunk:
                    idle = 0.0
                    yield chunk
                    continue
                if not recorder.is_running:
                    # Drain whatever was written between the last read and the
                    # recorder stopping, then end the response cleanly.
                    final = await asyncio.to_thread(handle.read, 65536)
                    if final:
                        yield final
                        continue
                    break
                await asyncio.sleep(0.25)
                idle += 0.25
                if idle >= STREAM_IDLE_TIMEOUT_SEC:
                    logger.warning(
                        "Tuner stream %s idle for %ss; closing", recording_id, idle
                    )
                    break
        except asyncio.CancelledError:
            # Client hung up (Plex switching channels). Normal, not an error.
            raise
        finally:
            await asyncio.to_thread(handle.close)

    return StreamingResponse(
        tail(),
        media_type="video/mp2t",
        headers={"Cache-Control": "no-cache, no-store", "Accept-Ranges": "none"},
    )


def _all_recordings() -> List[Dict[str, Any]]:
    """Recordings folder (flat) plus the organised library (recursive), newest first."""
    items = storage.list_recordings()
    root, _ = _library()
    if root:
        seen = {item["filepath"] for item in items}
        items += [recording_item(f) for f in library.walk(root)
                  if str(f) not in seen]      # a library set to the recordings dir itself
    items.sort(key=lambda item: item["modified_timestamp"], reverse=True)
    return items


def _library_file(dir_path: Optional[str], filename: str) -> Path:
    """The path a library endpoint may act on, or an HTTPException.

    `_safe_filename` blocks a directory in the name and `_resolve_library_dir`
    confines the folder to the allowlist by real path. Neither stopped a
    symlink *file* inside an allowed folder, which download served and
    delete/rename acted on, so it is refused here.
    """
    name = _safe_filename(filename)
    path = _resolve_library_dir(dir_path) / name
    if path.is_symlink():
        raise HTTPException(status_code=403, detail="Refusing to follow a symbolic link")
    return path


@app.get("/api/library")
async def list_library(dir_path: Optional[str] = None):
    """List completed recordings in library.

    With no dir_path: the recordings folder and the organised library together.
    With one: just that folder.
    """
    if dir_path:
        return {"library": storage.list_recordings(str(_resolve_library_dir(dir_path)))}
    return {"library": _all_recordings()}


@app.get("/api/stats/ads")
def ad_stats():
    """Share of each recording comskip marked as ads, by league and overall."""
    return commercials.read_stats()


@app.post("/api/library/rename")
async def rename_file(old_name: str = Form(...), new_name: str = Form(...), dir_path: Optional[str] = Form(None)):
    """Rename a recording file in library."""
    src_path = _library_file(dir_path, old_name)
    if _safe_filename(new_name).startswith("."):
        # Dot-files are hidden from the listing, so the file would vanish from it.
        raise HTTPException(status_code=400, detail="A name cannot start with a dot")
    _refuse_if_recording(src_path, "rename")
    success = storage.rename_recording(
        src_path.name, _safe_filename(new_name), str(src_path.parent),
    )
    if not success:
        raise HTTPException(status_code=400, detail="Rename failed. File might not exist or target name already exists.")
    return {"status": "success", "message": f"Renamed {old_name} to {new_name}"}


@app.delete("/api/library/{filename}")
async def delete_file(filename: str, dir_path: Optional[str] = None):
    """Delete a recording file from library."""
    file_path = _library_file(dir_path, filename)
    _refuse_if_recording(file_path, "delete")
    success = storage.delete_recording(file_path.name, str(file_path.parent))
    if not success:
        raise HTTPException(status_code=404, detail="File not found")
    return {"status": "success", "message": f"Deleted {filename}"}


@app.get("/api/library/download/{filename}")
async def download_file(filename: str, dir_path: Optional[str] = None):
    """Download or stream recording file."""
    file_path = _library_file(dir_path, filename)
    filename = file_path.name
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    # Was hardcoded to MPEG-TS, so a remuxed .mp4 downloaded with a Content-Type
    # that contradicted its contents.
    return FileResponse(
        path=file_path, filename=filename, media_type=media_type_for(filename)
    )
