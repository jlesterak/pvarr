#!/usr/bin/env python3
"""
PVArr followed teams: schedule a followed team's games without being asked.

Every PASS_SEC the server reads the saved list pages (app/eventlists.py), the
same pages and the same reader the Events tab uses, and hands the games found
to `pick`. A game with a followed team, a start time and no schedule yet becomes
an ordinary schedule (app/schedules.py): start LEAD_SEC before the listed time,
end at the listed end plus the keep-after setting. A page that lists such a
game without a start time, or without saying which of the teams' leagues it is
in, has that filled in from the public schedule first (`fill_from_schedule`).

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

from app import eventinfo, tags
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
# A page's time and the public schedule's this close are the same game.
SAME_GAME_SEC = 3600.0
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


def _starts(league: str, day: str, boards: Dict[tuple, list], provider) -> list:
    """tags.listed_starts for one league and day, asked once per `boards`."""
    key = (league, day)
    if key not in boards:
        boards[key] = []        # a failure is not retried in the same pass
        try:
            path = (tags.resolve_league(league) or {})["espn"]
            boards[key] = tags.listed_starts(provider.scoreboard(path, day))
        except Exception as exc:
            logger.info("Followed teams: the public %s schedule could not be read (%s).",
                        league, type(exc).__name__)
    return boards[key]


def _from_schedule(ev: Dict[str, Any], leagues: List[str], now: float,
                   boards: Dict[tuple, list], provider) -> Optional[Dict[str, Any]]:
    """`ev` with the league and start of the teams' next game in `leagues`
    within HORIZON_SEC, or None. A time the page gave must agree with it."""
    teams = _teams_of(ev)
    listed = float(ev["start_at"]) if ev.get("start_at") else None
    # The provider's days are US Eastern; six hours back covers a game under way.
    days = [time.strftime("%Y%m%d", time.gmtime(now + ahead - 5 * 3600))
            for ahead in (-6 * 3600, 0, 24 * 3600, HORIZON_SEC)]
    found = []
    for league in leagues:
        hours = eventinfo.duration_hours(league)
        for day in dict.fromkeys(days):
            fits = [start for names, start in _starts(league, day, boards, provider)
                    if len(teams) == 2 and teams <= names
                    and now < start + hours * 3600 and start <= now + HORIZON_SEC
                    and (listed is None or abs(start - listed) <= SAME_GAME_SEC)]
            if fits:
                found.append((min(fits), league, hours))
                break       # days ascend: this league's next game
    if not found:
        return None
    # Followed in two sports, two games coming: the page lists the next one.
    start, league, hours = min(found)
    return dict(ev, sport=league, league_known=True, league_guessed=False,
                start_at=start, end_at=start + hours * 3600, duration_hours=hours)


def fill_from_schedule(events: Iterable[Dict[str, Any]], follows: Iterable[Dict[str, Any]],
                       now: float, boards: Dict[tuple, list], provider=None) -> List[Dict[str, Any]]:
    """`events`, with a followed team's game that has no start time, or whose
    league the reader only guessed, completed from the public schedule.

    A league the page does name is kept: only a guess can change, and only to
    a league that team is followed in. A game the schedule does not list is
    returned as it came. Blocking (network), and only when such a game is on
    the page; `boards` keeps the answers of one pass. An event that does not
    parse is passed through.
    """
    provider = provider or tags.ESPNProvider()
    wanted: Dict[str, List[str]] = {}
    for f in follows:
        wanted.setdefault(tags._fold(f["team"]), []).append(f["league"])
    out = []
    for ev in events:
        try:
            guessed = bool(ev.get("league_guessed"))
            leagues = [lg for team in sorted(_teams_of(ev)) for lg in wanted.get(team, [])
                       if guessed or lg == ev.get("sport")]
            if leagues and (guessed or not ev.get("start_at")):
                full = _from_schedule(ev, list(dict.fromkeys(leagues)), now, boards, provider)
                if full is None and not ev.get("start_at"):
                    logger.info("Followed teams: %s vs %s is listed without a start time, and the "
                                "public schedule has no such game in the next 48 hours.",
                                clean_name(ev["team_a"]), clean_name(ev["team_b"]))
                ev = full or ev
        except (KeyError, TypeError, ValueError):
            pass
        out.append(ev)
    return out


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
