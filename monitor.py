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

import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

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
#
# With con_timestamp 1, each line begins with MM/DD/YYYY - HH:MM:SS:
# (optionally prefixed by "L " on some Source builds). That timestamp is only
# at the line start, so it is bundled into regex group "killer" and breaks
# equality with player_name for kills unless stripped first.
# ---------------------------------------------------------------------------

_CONSOLE_LINE_PREFIX_RE = re.compile(
    r"^(?:L )?\d{1,2}/\d{1,2}/\d{4} - \d{1,2}:\d{2}:\d{2}: "
)


def _strip_console_line_prefix(line: str) -> str:
    return _CONSOLE_LINE_PREFIX_RE.sub("", line, count=1)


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
        line = _strip_console_line_prefix(line.strip())
        if not line:
            return

        # Kill / Death
        if m := _KILL_RE.search(line):
            killer = m.group("killer").strip()
            victim = m.group("victim").strip()
            weapon = m.group("weapon").strip()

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

    def on_created(self, event) -> None:
        """Handles the case where console.log is created after the app starts."""
        if Path(event.src_path).resolve() == self._path:
            with self._lock:
                self._pos = 0   # read from beginning of new file
            self._read_new_lines()

    def on_modified(self, event) -> None:
        if Path(event.src_path).resolve() == self._path:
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
                for line in data.splitlines():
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