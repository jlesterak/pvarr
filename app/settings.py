#!/usr/bin/env python3
"""
PVArr settings the dashboard's Settings tab can change without a restart.

Each managed setting is still an environment variable, read where it is used
(`server._min_free_gb`, `quality.preferred_channels`, `commercials.mode`...).
This store only decides what that variable holds: a value saved on the page
wins, otherwise whatever `.env` / the container set at start, otherwise the
reader's own default. A save writes `settings.json` in the config dir and sets
the variable at once; a reset puts back the start-up value.

Only tuning knobs live here. Paths, ports, the tuner id and notification URLs
(they carry tokens, and the dashboard has no login) stay in `.env`.

Never raises at the caller; an unwritable directory keeps changes for this run
only, and says so once.
"""

import json
import logging
import math
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.sessions import config_dir

logger = logging.getLogger("PVArrSettings")

SCHEMA_VERSION = 1
MAX_TEXT = 300

# When a change takes effect, shown on the Settings tab.
NEXT_RECORDING = "applies to the next recording"      # frozen into a recorder at its start
AT_FINISH = "applies to recordings that finish from now on, including the one running"
AT_RESTART = "used when PVArr restarts"                 # only the resume check reads it

# key, group, label, type, default (as the reader sees it), help, plus
# min/max (numbers), choices (choice) and when a change takes effect.
SETTINGS: List[Dict[str, Any]] = [
    {"key": "PVARR_MIN_FREE_GB", "group": "Recording", "label": "Minimum free space (GB)",
     "type": "float", "min": 0, "max": 1000, "default": "5", "applies": NEXT_RECORDING,
     "help": "A recording stops, and a new one is refused, below this much free space. 0 turns the guard off."},
    {"key": "PVARR_MAX_HOURS", "group": "Recording", "label": "Longest recording without an end (hours)",
     "type": "float", "min": 0, "max": 48, "default": "6", "applies": NEXT_RECORDING,
     "help": "Stops a capture nobody gave an end time to. A recording's own end time always wins. 0 = no limit."},
    {"key": "PVARR_MAX_RESUME_ATTEMPTS", "group": "Recording", "label": "Resumes after a restart",
     "type": "int", "min": 0, "max": 10, "default": "3", "applies": AT_RESTART,
     "help": "How many restarts in a row may pick a recording back up before it is finished off instead."},
    {"key": "PVARR_MAX_RESUME_GAP", "group": "Recording", "label": "Longest gap a restart may resume (seconds)",
     "type": "int", "min": 0, "max": 3600, "default": "300", "applies": AT_RESTART,
     "help": "A recording whose file sat untouched longer than this is finished off after a restart, not reconnected."},
    {"key": "PVARR_PREFERRED_CHANNELS", "group": "Stream picking", "label": "Preferred channels",
     "type": "text", "default": "", "applies": "now",
     "help": "Comma-separated words, strongest first. A link whose event-page row or URL has one is tried first "
             "and ranked above every other stream that keeps up."},
    {"key": "PVARR_PREFERRED_MIN_HEIGHT", "group": "Stream picking", "label": "Preferred channels: lowest resolution",
     "type": "int", "min": 0, "max": 2160, "default": "720", "applies": "now",
     "help": "A preferred channel measured below this many lines (e.g. 720) is ranked like any other stream. 0 = any."},
    {"key": "PVARR_RANK_STREAMS", "group": "Stream picking", "label": "Measure and rank streams",
     "type": "bool", "default": "1", "applies": "now",
     "help": "Measure each working stream (resolution, speed, picture) and use the best first. "
             "Costs 2-10 MB per stream; turn off on a metered connection."},
    {"key": "PVARR_BROWSER_TIMEOUT", "group": "Stream picking", "label": "Browser sidecar time per page (seconds)",
     "type": "int", "min": 10, "max": 60, "default": "30", "applies": "now",
     "help": "Only used when the browser sidecar is set up."},
    {"key": "PVARR_FLARESOLVERR_TIMEOUT", "group": "Stream picking", "label": "FlareSolverr time per page (seconds)",
     "type": "int", "min": 10, "max": 300, "default": "120", "applies": "now",
     "help": "Only used when FlareSolverr is set up. Some challenges take over a minute."},
    {"key": "PVARR_FOLLOW_KEEP_MIN", "group": "Recording", "label": "Followed games: keep after (minutes)",
     "type": "int", "min": 0, "max": 120, "default": "30", "applies": "games scheduled from now on",
     "help": "Recording time kept past a followed team's listed end, for overtime and late starts."},
    {"key": "PVARR_COMSKIP", "group": "Commercials", "label": "Detect commercials",
     "type": "bool", "default": "0", "applies": AT_FINISH,
     "help": "Run commercial detection on each finished recording: roughly 20-40 minutes of CPU per game."},
    {"key": "PVARR_COMSKIP_MODE", "group": "Commercials", "label": "What to do with breaks",
     "type": "choice", "choices": ["chapters", "cut"], "default": "chapters", "applies": AT_FINISH,
     "help": "chapters marks skip points and changes nothing else; cut also removes the breaks from the file."},
    {"key": "PVARR_COMSKIP_KEEP_ORIGINAL", "group": "Commercials", "label": "Keep the uncut original",
     "type": "bool", "default": "1", "applies": AT_FINISH,
     "help": "With cut, keep the uncut file alongside as a hidden .original.mp4."},
]
BY_KEY = {s["key"]: s for s in SETTINGS}

_TRUE = ("1", "true", "yes", "on")


def _normalise(spec: Dict[str, Any], value: Any) -> str:
    """The value as the reader expects it, or ValueError with a message."""
    kind = spec["type"]
    if kind == "bool":
        if isinstance(value, bool):
            return "1" if value else "0"
        text = str(value).strip().lower()
        if text in _TRUE:
            return "1"
        if text in ("0", "false", "no", "off"):
            return "0"
        raise ValueError("must be on or off")
    if kind in ("int", "float"):
        if isinstance(value, bool):
            raise ValueError("must be a number")
        try:
            number = float(str(value).strip())
        except ValueError:
            raise ValueError("must be a number") from None
        if not math.isfinite(number):
            raise ValueError("must be a number")
        if kind == "int" and number != int(number):
            raise ValueError("must be a whole number")
        if number < spec["min"] or number > spec["max"]:
            raise ValueError(f"must be between {spec['min']} and {spec['max']}")
        number += 0.0       # -0 reads as 0
        return str(int(number)) if kind == "int" else f"{number:g}"
    if kind == "choice":
        text = str(value).strip().lower()
        if text not in spec["choices"]:
            raise ValueError("must be one of " + ", ".join(spec["choices"]))
        return text
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ValueError("must be text")
    text = " ".join(str(value).split())     # text: one line
    if len(text) > MAX_TEXT:
        raise ValueError(f"is longer than {MAX_TEXT} characters")
    if any(not c.isprintable() for c in text):
        raise ValueError("has control characters")
    return text


class SettingsStore:
    """Saved settings, mirrored to one JSON file like eventlists.ListPageStore."""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else (config_dir() / "settings.json")
        self.saved: Dict[str, str] = {}
        # What each variable held before this store touched it (None: unset).
        self.startup: Dict[str, Optional[str]] = {k: os.environ.get(k) for k in BY_KEY}
        self.enabled = True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._disable(exc)
        self._load()

    def _disable(self, exc: Exception) -> None:
        if self.enabled:
            logger.warning("Settings changed on the dashboard will not survive a restart (%s). "
                           "Fix ownership of the config mount.", exc)
        self.enabled = False

    def _load(self) -> None:
        if not self.enabled or not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Ignoring unreadable settings file %s: %s", self.path, exc)
            return
        if (not isinstance(data, dict) or data.get("schema") != SCHEMA_VERSION
                or not isinstance(data.get("settings") or {}, dict)):
            try:
                os.replace(self.path, self.path.with_suffix(".json.bak"))
            except OSError:
                pass
            logger.warning("Set aside settings file %s: not a settings file PVArr can read "
                           "(kept as .bak).", self.path)
            return
        for key, value in (data.get("settings") or {}).items():
            spec = BY_KEY.get(key)
            if spec is None:
                continue        # a setting a later version dropped: ignored, not fatal
            try:
                self.saved[key] = _normalise(spec, value)
            except ValueError as exc:
                logger.warning("Ignoring saved %s=%r: %s", key, value, exc)

    def apply_saved(self) -> None:
        """Put every saved value into the environment (start-up)."""
        for key, value in self.saved.items():
            os.environ[key] = value

    def _save(self) -> bool:
        if not self.enabled:
            return False
        try:
            payload = {"schema": SCHEMA_VERSION, "settings": dict(sorted(self.saved.items()))}
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".tmp-settings-",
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

    def update(self, changes: Dict[str, Any]) -> Dict[str, str]:
        """Validate every change; apply and save them only if all are valid.

        Returns {key: message} for the ones refused (then nothing changed).
        """
        errors: Dict[str, str] = {}
        clean: Dict[str, str] = {}
        if not isinstance(changes, dict):
            return {"": "expected an object of settings"}
        for key, value in changes.items():
            spec = BY_KEY.get(key)
            if spec is None:
                errors[str(key)[:64]] = "is not a setting the dashboard can change"
                continue
            try:
                clean[key] = _normalise(spec, value)
            except ValueError as exc:
                errors[key] = f"{spec['label']} {exc}"
        if errors:
            return errors
        for key, value in clean.items():
            self.saved[key] = value
            os.environ[key] = value
            logger.info("Setting %s changed on the dashboard to %r.", key, value)
        if clean:
            self._save()
        return {}

    def reset(self, key: str) -> bool:
        """Back to the start-up value (`.env`, or the built-in default)."""
        if key not in BY_KEY:
            return False
        self.saved.pop(key, None)
        original = self.startup.get(key)
        if original is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = original
        logger.info("Setting %s reset to its %s.", key, "value from .env" if original is not None else "default")
        self._save()
        return True

    def describe(self) -> Dict[str, Any]:
        """Every setting with its current value and where that comes from."""
        out = []
        for spec in SETTINGS:
            key = spec["key"]
            if key in self.saved:
                value, source = self.saved[key], "page"
            elif self.startup.get(key) is not None:
                value, source = self.startup[key], "env"
            else:
                value, source = spec["default"], "default"
            if spec["type"] == "bool":
                shown: Any = str(value).strip().lower() in _TRUE
            else:
                shown = value
            out.append({**{k: v for k, v in spec.items()}, "value": shown, "source": source,
                        "env_value": self.startup.get(key)})
        return {"settings": out, "persistent": self.enabled}
