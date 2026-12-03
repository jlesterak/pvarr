#!/usr/bin/env python3
"""
PVArr followed teams: schedule a followed team's games without being asked.

Every PASS_SEC the server reads the saved list pages (app/eventlists.py), the
same pages and the same reader the Events tab uses, and hands the games found
to `pick`. A game with a followed team, a listed start time and no schedule
yet becomes an ordinary schedule (app/schedules.py): start LEAD_SEC before the
listed time, end at the listed end plus the keep-after setting.

Each game is scheduled once: every followed team in it is claimed near that
start time until CLAIM_KEEP_SEC after the window ends, so a schedule the
operator cancels is not put back, a game whose listed time moves is not
scheduled twice, and a page listing a team against many opponents at once
yields one schedule.

Persistence mirrors eventlists.py: one small JSON file under the config
directory, written atomically, never raising at the caller.
"""

import json
import logging
import math
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app import tags
from app.sessions import config_dir

logger = logging.getLogger("PVArrFollows")

SCHEMA_VERSION = 1
MAX_FOLLOWS = 30
PASS_SEC = 30 * 60.0
# Same as the Events tab's default "Start 5 min early".
LEAD_SEC = 5 * 60.0
# Games further out are left for a later pass: list pages rarely carry
# working links that early, and the schedule list is shared with the operator.
HORIZON_SEC = 48 * 3600.0
CLAIM_KEEP_SEC = 24 * 3600.0
# A followed team's game listed again this close to a claimed one is that
# game (a page moved its time, or two pages disagree), never a second one.
CLAIM_NEAR_SEC = 12 * 3600.0
MAX_CLAIMS = 500
# Waiting followed schedules at most; the rest of schedules.MAX_LIVE_JOBS stays
# free for schedules made by hand.
MAX_FOLLOWED_JOBS = 15
MAX_PER_PASS = MAX_FOLLOWED_JOBS
MAX_NAME = 60
KEEP_ENV = "PVARR_FOLLOW_KEEP_MIN"
KEEP_DEFAULT_MIN = 30.0


def keep_after_sec() -> float:
    """Minutes kept after a followed game's listed end (Settings tab), in seconds."""
    try:
        minutes = float(os.environ.get(KEEP_ENV, KEEP_DEFAULT_MIN))
    except ValueError:
        minutes = KEEP_DEFAULT_MIN
    return max(0.0, min(minutes, 120.0)) * 60.0


def _teams_of(event: Dict[str, Any]) -> set:
    return {tags._fold(event.get("team_a", "")), tags._fold(event.get("team_b", ""))}


def clean_name(name: str) -> str:
    """A team name a page wrote, safe for a schedule, a file name and a
    notification: letters, spaces and . & ' - only (digits could be a score),
    at most MAX_NAME characters. A name the snapshot knows is never passed here."""
    text = " ".join(re.sub(r"[^A-Za-z .&'-]+", " ", name or "").split())
    return text[:MAX_NAME].strip() or "Opponent"


def _covered(teams: set, start: float, end: float, jobs: Iterable[Dict[str, Any]],
             claimed: Iterable[Dict[str, Any]]) -> bool:
    """True when a followed team in `teams` (folded names) already has a game
    near this one: a schedule whose window overlaps (made by hand or by an
    earlier pass), or a claim within CLAIM_NEAR_SEC of `start`. A team plays
    one game at a time, so a page listing it against many opponents, or the
    same game at a shifted time, yields one schedule."""
    for job in jobs:
        if teams & _teams_of(job) and float(job.get("start_at") or 0) < end \
                and float(job.get("end_time") or 0) > start:
            return True
    return any(c.get("team") in teams and abs(float(c.get("start", 0)) - start) < CLAIM_NEAR_SEC
               for c in claimed)


def window(event: Dict[str, Any], keep_sec: float) -> tuple:
    """(start, end) to schedule a followed game with a listed start time."""
    start_at = float(event["start_at"])
    hours = float(event.get("duration_hours") or 3.0)
    return start_at - LEAD_SEC, start_at + hours * 3600 + keep_sec


def pick(events: Iterable[Dict[str, Any]], follows: Iterable[Dict[str, Any]],
         jobs: Iterable[Dict[str, Any]], claimed: Iterable[Dict[str, Any]], now: float,
         keep_sec: float, limit: int = MAX_PER_PASS) -> List[Dict[str, Any]]:
    """The games to schedule now, at most `limit`, each with `start`, `end`
    and `followed` (the folded followed names in it) added.

    A followed team plays (same league, same name after folding) in a game
    with a listed start within HORIZON_SEC whose window is still open, and
    that team has no schedule or claim near it (`_covered`). Pure: the
    caller claims and creates. An event that does not parse is skipped.
    """
    wanted: Dict[str, set] = {}
    for f in follows:
        wanted.setdefault(f["league"], set()).add(tags._fold(f["team"]))
    taken: List[Dict[str, Any]] = list(jobs)
    out: List[Dict[str, Any]] = []
    for ev in events:
        if len(out) >= limit:
            break
        try:
            if not ev.get("start_at") or not ev.get("league_known"):
                continue
            mine = _teams_of(ev) & wanted.get(ev.get("sport", ""), set())
            if not mine:
                continue
            start, end = window(ev, keep_sec)
            if float(ev["start_at"]) > now + HORIZON_SEC or end <= now:
                continue
            if _covered(mine, start, end, taken, claimed):
                continue
            names = {}
            for side in ("team_a", "team_b"):
                raw = str(ev.get(side) or "")
                known = tags.find_team(raw)
                names[side] = raw if known else clean_name(raw)
            game = dict(ev, **names, start=max(start, now), end=end, followed=sorted(mine))
        except (KeyError, TypeError, ValueError):
            continue
        out.append(game)
        taken.append({"team_a": game["team_a"], "team_b": game["team_b"],
                      "start_at": start, "end_time": end})
    return out


class FollowStore:
    """Followed teams and claimed games, mirrored to config/follows.json."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else (config_dir() / "follows.json")
        self.teams: Dict[str, Dict[str, Any]] = {}
        self.claimed: List[Dict[str, Any]] = []
        self.enabled = True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._disable(exc)
        self._load()

    def _disable(self, exc: Exception) -> None:
        if self.enabled:
            logger.warning("Followed teams will not survive a restart (%s). "
                           "Fix ownership of the config mount.", exc)
        self.enabled = False

    def _load(self) -> None:
        if not self.enabled or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring unreadable follow file %s: %s", self.path, exc)
            return
        if not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION:
            try:
                os.replace(self.path, self.path.with_suffix(".json.bak"))
            except OSError:
                pass
            logger.warning("Set aside follow file %s: unknown schema (kept as .bak).", self.path)
            return
        for team in (data.get("teams") or [])[:MAX_FOLLOWS]:
            if isinstance(team, dict) and team.get("id") and team.get("league") and team.get("team"):
                self.teams[str(team["id"])] = team
        for c in (data.get("claimed") or [])[-MAX_CLAIMS:]:
            if isinstance(c, dict) and isinstance(c.get("team"), str) and all(
                    isinstance(c.get(k), (int, float)) and math.isfinite(c[k])
                    for k in ("start", "until")):
                self.claimed.append({"team": c["team"][:200], "start": float(c["start"]),
                                     "until": float(c["until"])})
        for team in list(self.teams.values()):
            if not (isinstance(team["league"], str) and isinstance(team["team"], str)):
                del self.teams[str(team["id"])]
        self.prune(time.time())

    def save(self) -> bool:
        if not self.enabled:
            return False
        try:
            payload = {"schema": SCHEMA_VERSION, "teams": self.all(), "claimed": self.claimed}
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".tmp-follows-",
                                       suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, indent=2)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return True
        except (OSError, TypeError, ValueError) as exc:
            self._disable(exc)
            return False

    def add(self, league: str, team: str) -> Dict[str, Any]:
        """Follow a team the snapshot knows, by its canonical name; the entry
        already there if followed. Raises ValueError or OverflowError."""
        league, team = (league or "").strip(), (team or "").strip()
        match = [name for lg, name in tags.find_team(team) if lg == league]
        if not match:
            raise ValueError("Pick a team from the suggestions (league and team)")
        for entry in self.teams.values():
            if entry["league"] == league and entry["team"] == match[0]:
                return entry
        if len(self.teams) >= MAX_FOLLOWS:
            raise OverflowError(f"{MAX_FOLLOWS} teams are already followed; remove one first")
        entry = {"id": uuid.uuid4().hex[:8], "league": league, "team": match[0],
                 "created_at": time.time()}
        self.teams[entry["id"]] = entry
        self.save()
        return entry

    def remove(self, follow_id: str) -> bool:
        if self.teams.pop(follow_id, None) is None:
            return False
        self.save()
        return True

    def claim(self, game: Dict[str, Any], now: float) -> None:
        """Mark each followed team of a scheduled `game` (from `pick`) as
        playing at its listed start (saved by the caller)."""
        for team in game["followed"]:
            self.claimed.append({"team": team, "start": float(game["start_at"]),
                                 "until": float(game["end"])})
        self.prune(now)

    def prune(self, now: float) -> None:
        """Forget games whose window closed over CLAIM_KEEP_SEC ago; keep the newest MAX_CLAIMS."""
        self.claimed = [c for c in self.claimed if c["until"] >= now - CLAIM_KEEP_SEC][-MAX_CLAIMS:]

    def all(self) -> List[Dict[str, Any]]:
        return sorted(self.teams.values(), key=lambda t: float(t.get("created_at") or 0))
