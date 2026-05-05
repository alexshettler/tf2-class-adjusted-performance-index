"""
monitor.py — TF2 console.log watcher and event parser.

Watches the TF2 console.log file for new lines and emits structured
LogEvent objects via registered callbacks. Uses watchdog for efficient
file-system notifications rather than polling.

To enable logging in TF2, add to your autoexec.cfg:
    con_logfile console.log
    con_timestamp 1
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

# #region agent log
_DBG_LOG = Path(__file__).parent / "debug-32527d.log"
def _dbg(msg: str, data: dict, hyp: str) -> None:
    entry = {"sessionId": "32527d", "timestamp": int(time.time()*1000),
             "location": "monitor.py", "message": msg, "data": data, "hypothesisId": hyp}
    try:
        with open(_DBG_LOG, "a", encoding="utf-8") as _f:
            _f.write(json.dumps(entry) + "\n")
    except Exception:
        pass
# #endregion

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

# ---------------------------------------------------------------------------
# Default log path — override by passing log_path to LogWatcher
# Tries console.log first, then extensionless 'console', whichever exists.
# ---------------------------------------------------------------------------
_TF2_TF_DIR = Path(r"C:\Program Files (x86)\Steam\steamapps\common\Team Fortress 2\tf")

def _detect_log_path() -> Path:
    for name in ("console.log", "console"):
        p = _TF2_TF_DIR / name
        if p.exists():
            return p
    return _TF2_TF_DIR / "console.log"   # default even if not yet created

DEFAULT_LOG_PATH = _detect_log_path()

# ---------------------------------------------------------------------------
# Regex patterns — TF2 CLIENT console log format
#
# con_logfile writes simplified lines, NOT the Source server log format.
# Client format: "PlayerName killed PlayerName with weapon."
# ---------------------------------------------------------------------------

# Kill: "Killer killed Victim with weapon."  (optional " (crit)" suffix)
# Negative lookahead skips dead-player chat lines that also contain "killed".
_KILL_RE = re.compile(
    r'^(?!\*DEAD\*)'
    r'(?P<killer>.+?) killed (?P<victim>.+?) with (?P<weapon>[a-zA-Z0-9_]+)\.'
)

# Suicide: some weapons log "Player suicided." directly
_SUICIDE_RE = re.compile(r'^(?P<player>.+?) suicided\.')

# Objective / capture events in client log
# e.g. "PlayerName captured Point X for team Y"
#      "PlayerName defended Point X for team Y"
#      "PlayerName picked up the intelligence"
_CAPTURE_RE = re.compile(
    r'^(?P<player>.+?) (?P<event>captured|defended|picked up the intelligence)'
)

# Damage and healing are NOT present in the standard client con_logfile.
# These patterns are kept for completeness (competitive/RCON logs only).
_DAMAGE_RE = re.compile(
    r'"(?P<attacker>[^"<]+)<\d+><[^>]*><[^>]*>" triggered "damage" against '
    r'"(?P<victim>[^"<]+)<\d+><[^>]*><[^>]*>" \(damage "(?P<amount>\d+)"\)'
)
_HEAL_RE = re.compile(
    r'"(?P<healer>[^"<]+)<\d+><[^>]*><[^>]*>" triggered "healed" against '
    r'"(?P<patient>[^"<]+)<\d+><[^>]*><[^>]*>" \(healing "(?P<amount>\d+)"\)'
)

# Ubercharge (client log: "Player deployed Uber Charge on Patient")
_UBER_RE = re.compile(
    r'^(?P<medic>.+?) deployed Uber Charge on (?P<patient>.+?)$'
)

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class LogEvent:
    kind: str          # 'kill' | 'death' | 'suicide' | 'capture' | 'damage' | 'heal' | 'uber'
    actor: str = ""    # player who performed the action
    target: str = ""   # player who received it (if applicable)
    weapon: str = ""
    team: str = ""
    value: int = 0     # damage amount, healing amount, etc.
    extra: str = ""    # raw event name or supplementary info
    timestamp: float = field(default_factory=time.time)

    def display_text(self) -> str:
        """Short human-readable description for the live feed."""
        if self.kind == "kill":
            return f"Killed {self.target} ({self.weapon})"
        if self.kind == "death":
            return f"Died to {self.actor} ({self.weapon})"
        if self.kind == "suicide":
            return f"{self.actor} suicided"
        if self.kind == "capture":
            return f"Objective: {self.extra}"
        if self.kind == "damage":
            return f"Dealt {self.value} dmg to {self.target}"
        if self.kind == "heal":
            return f"Healed {self.target} for {self.value}"
        if self.kind == "uber":
            return f"Uber deployed by {self.actor}"
        return f"{self.kind}: {self.actor}"


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
class TF2LogParser:
    """Stateless regex parser.  Register callbacks with on_event()."""

    def __init__(self, player_name: str = ""):
        self.player_name = player_name.strip()
        self._callbacks: list[Callable[[LogEvent], None]] = []

    def on_event(self, cb: Callable[[LogEvent], None]) -> None:
        self._callbacks.append(cb)

    def _emit(self, event: LogEvent) -> None:
        for cb in self._callbacks:
            try:
                cb(event)
            except Exception:
                pass

    def parse_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return

        # #region agent log
        kill_matched = bool(_KILL_RE.search(line))
        if kill_matched:
            _dbg("kill regex matched", {"line": line[:120]}, "H-A")
        # #endregion

        # Kill / Death
        if m := _KILL_RE.search(line):
            killer = m.group("killer").strip()
            victim = m.group("victim").strip()
            weapon = m.group("weapon").strip()

            # #region agent log
            _dbg("kill parsed", {"killer": killer, "victim": victim, "weapon": weapon,
                 "player_name": self.player_name,
                 "killer_matches": killer == self.player_name,
                 "victim_matches": victim == self.player_name}, "H-B")
            # #endregion

            if self.player_name and killer == self.player_name:
                self._emit(LogEvent("kill", actor=killer, target=victim, weapon=weapon))
            elif self.player_name and victim == self.player_name:
                self._emit(LogEvent("death", actor=killer, target=victim, weapon=weapon))
            elif not self.player_name:
                self._emit(LogEvent("kill", actor=killer, target=victim, weapon=weapon))
            return

        # Suicide — only emit for the tracked player (or everyone when no filter set)
        if m := _SUICIDE_RE.search(line):
            player = m.group("player").strip()
            if not self.player_name or player == self.player_name:
                self._emit(LogEvent("suicide", actor=player))
            return

        # Objective
        if m := _CAPTURE_RE.search(line):
            self._emit(
                LogEvent("capture", actor=m.group("player").strip(), extra=m.group("event"))
            )
            return

        # Damage
        if m := _DAMAGE_RE.search(line):
            attacker = m.group("attacker").strip()
            victim = m.group("victim").strip()
            amount = int(m.group("amount"))
            if not self.player_name or attacker == self.player_name:
                self._emit(LogEvent("damage", actor=attacker, target=victim, value=amount))
            return

        # Healing
        if m := _HEAL_RE.search(line):
            healer = m.group("healer").strip()
            patient = m.group("patient").strip()
            amount = int(m.group("amount"))
            if not self.player_name or healer == self.player_name:
                self._emit(LogEvent("heal", actor=healer, target=patient, value=amount))
            return

        # Ubercharge
        if m := _UBER_RE.search(line):
            medic = m.group("medic").strip()
            if not self.player_name or medic == self.player_name:
                self._emit(LogEvent("uber", actor=medic))
            return

        # #region agent log — confirm post-fix which lines still don't match
        if " killed " in line and not line.startswith("*DEAD*"):
            _dbg("kill line still unmatched", {"line": line[:160]}, "H-A")
        # #endregion


# ---------------------------------------------------------------------------
# Watchdog handler
# ---------------------------------------------------------------------------
class _TailHandler(FileSystemEventHandler):
    """Reads only newly appended bytes to avoid re-parsing the whole file."""

    def __init__(self, path: Path, parser: TF2LogParser) -> None:
        super().__init__()
        self._path = path.resolve()
        self._parser = parser
        self._lock = threading.Lock()
        self._pos: int = self._path.stat().st_size if self._path.exists() else 0
        # #region agent log
        _dbg("TailHandler init", {"path": str(self._path),
             "file_exists": self._path.exists(), "initial_pos": self._pos}, "H-A")
        # #endregion

    def on_created(self, event) -> None:
        """Handles the case where console.log is created after the app starts."""
        if Path(event.src_path).resolve() == self._path:
            # #region agent log
            _dbg("on_created fired", {"src": event.src_path}, "H-D")
            # #endregion
            with self._lock:
                self._pos = 0   # read from beginning of new file
            self._read_new_lines()

    def on_modified(self, event) -> None:
        if Path(event.src_path).resolve() == self._path:
            # #region agent log
            _dbg("on_modified fired", {"src": event.src_path}, "H-C")
            # #endregion
            self._read_new_lines()

    def poll(self) -> None:
        """Explicit poll — called on a timer as a fallback when watchdog events don't fire."""
        self._read_new_lines()

    def _read_new_lines(self) -> None:
        if not self._path.exists():
            return
        with self._lock:
            try:
                file_size = self._path.stat().st_size
                if self._pos > file_size:
                    # File was truncated/recreated (TF2 restart) — reset position
                    # #region agent log
                    _dbg("file truncated, resetting pos",
                         {"old_pos": self._pos, "file_size": file_size}, "H-D")
                    # #endregion
                    self._pos = 0

                if self._pos == file_size:
                    return  # nothing new

                # TF2 writes in the system code page on Windows; try cp1252 first
                for enc in ("utf-8", "cp1252", "latin-1"):
                    try:
                        with open(self._path, "r", encoding=enc, errors="strict") as fh:
                            fh.seek(self._pos)
                            data = fh.read()
                            new_pos = fh.tell()
                        break
                    except (UnicodeDecodeError, LookupError):
                        data = ""
                        new_pos = self._pos
                else:
                    return

                if not data:
                    return

                self._pos = new_pos
                # #region agent log
                lines = data.splitlines()
                _dbg("new lines read", {"count": len(lines), "bytes": len(data),
                     "sample": lines[:2]}, "H-A")
                # #endregion
                for line in lines:
                    self._parser.parse_line(line)

            except OSError:
                pass


# ---------------------------------------------------------------------------
# Public watcher
# ---------------------------------------------------------------------------
class LogWatcher:
    """
    Tails the TF2 console.log file.

    Uses watchdog for low-latency event-driven updates.  A poll() method is
    also exposed so the caller can run a fallback timer — this covers cases
    where watchdog events are not delivered (e.g. network drives, some AV
    products, or buffered writes that don't flush).
    """

    def __init__(
        self,
        parser: TF2LogParser,
        log_path: Path = DEFAULT_LOG_PATH,
    ) -> None:
        self._path = Path(log_path)
        self._parser = parser
        self._observer: Optional[Observer] = None
        self._handler: Optional[_TailHandler] = None

    @property
    def log_path(self) -> Path:
        return self._path

    @property
    def log_exists(self) -> bool:
        return self._path.exists()

    def start(self) -> bool:
        """
        Returns True when the parent directory exists and the observer started.
        Returns False if the TF2 directory cannot be found.
        """
        parent = self._path.parent
        # #region agent log
        _dbg("LogWatcher.start", {"path": str(self._path),
             "parent_exists": parent.exists(),
             "file_exists": self._path.exists()}, "H-B")
        # #endregion

        if not parent.exists():
            return False

        self._handler = _TailHandler(self._path, self._parser)
        self._observer = Observer()
        self._observer.schedule(self._handler, str(parent), recursive=False)
        self._observer.start()
        return True

    def poll(self) -> None:
        """Manually trigger a read — call this on a timer as a watchdog fallback."""
        if self._handler is not None:
            self._handler.poll()

    def stop(self) -> None:
        if self._observer and self._observer.is_alive():
            self._observer.stop()
            self._observer.join()
