"""
app.py — TF2 Box Plus-Minus (BPM) Dashboard

Main entry point.  Launches a dark-mode PyQt6 window that:
  • Watches TF2's console.log for kill/death/damage/heal events (monitor.py)
  • Periodically OCR-scrapes the scoreboard on Tab release or a 30-s timer (vision.py)
  • Calculates BPM, OBPM, and DBPM using Z-score / weighted math
  • Displays everything in a high-contrast secondary-monitor dashboard

Run:
    python app.py [--player "YourName"] [--log "path/to/console.log"]
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import (
    QObject, QTimer, Qt, QThread, pyqtSignal, pyqtSlot
)
from PyQt6.QtGui import QColor, QFont, QPalette
from PyQt6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QMainWindow, QSizePolicy, QScrollArea, QSplitter,
    QStatusBar, QVBoxLayout, QWidget, QGridLayout, QGroupBox,
    QLineEdit, QPushButton, QComboBox,
)
from PyQt6.QtGui import QImage, QPixmap

from monitor import LogEvent, LogWatcher, TF2LogParser, DEFAULT_LOG_PATH
from vision import ScoreboardData, ScoreboardScraper

# #region agent log
import json as _json
_DBG_LOG_APP = Path(__file__).parent / "debug-32527d.log"
def _dbg_app(msg: str, data: dict, hyp: str) -> None:
    entry = {"sessionId": "32527d", "timestamp": int(time.time()*1000),
             "location": "app.py", "message": msg, "data": data, "hypothesisId": hyp}
    try:
        with open(_DBG_LOG_APP, "a", encoding="utf-8") as _f:
            _f.write(_json.dumps(entry) + "\n")
    except Exception:
        pass
# #endregion

# Stats used in BPM breakdown (same keys as _session_stat_contributions).
_BPM_STAT_KEYS: tuple[str, ...] = (
    "damage",
    "kills",
    "backstabs",
    "headshots",
    "destruction",
    "deaths",
    "healing",
    "assists",
    "captures",
    "defenses",
    "invuns",
    "teleports",
)
_STAT_LABELS: dict[str, str] = {
    "damage": "Damage",
    "kills": "Kills",
    "backstabs": "Backstabs",
    "headshots": "Headshots",
    "destruction": "Destruction",
    "deaths": "Deaths",
    "healing": "Healing",
    "assists": "Assists",
    "captures": "Captures",
    "defenses": "Defenses",
    "invuns": "Übers",
    "teleports": "Teleports",
}

# ---------------------------------------------------------------------------
# BPM Calculation Engine
# ---------------------------------------------------------------------------

# Per-class baselines (μ, σ) expressed as stats PER 10 MINUTES of play.
# All ten tracked stats are included so each can contribute to BPM.
CLASS_BASELINES: dict[str, dict[str, dict[str, float]]] = {
    #            damage  kills  deaths  healing  assists  backstabs  headshots  captures  defenses  destruction  invuns  teleports
    "Scout": {
        "mu":    {"damage": 2267, "kills": 7.5, "deaths": 6.2, "healing": 150, "assists": 3.4, "backstabs": 0, "headshots": 0, "captures": 1.7, "defenses": 0.8, "destruction": 0.6, "invuns": 0, "teleports": 0},
        "sigma": {"damage":  583, "kills": 2.7, "deaths": 1.8, "healing":  73, "assists": 1.4, "backstabs": 1, "headshots": 1, "captures": 0.9, "defenses": 0.5, "destruction": 0.4, "invuns": 1, "teleports": 1},
    },
    "Soldier": {
        "mu":    {"damage": 3270, "kills": 8.6, "deaths": 6.7, "healing": 283, "assists": 4.8, "backstabs": 0, "headshots": 0, "captures": 0.8, "defenses": 1.6, "destruction": 1.2, "invuns": 0, "teleports": 0},
        "sigma": {"damage":  700, "kills": 2.2, "deaths": 1.6, "healing": 113, "assists": 1.7, "backstabs": 1, "headshots": 1, "captures": 0.5, "defenses": 0.7, "destruction": 0.6, "invuns": 1, "teleports": 1},
    },
    "Pyro": {
        "mu":    {"damage": 2500, "kills": 6.5, "deaths": 7.1, "healing":   0, "assists": 6.1, "backstabs": 0, "headshots": 0, "captures": 0.6, "defenses": 1.7, "destruction": 1.1, "invuns": 0, "teleports": 0},
        "sigma": {"damage":  800, "kills": 2.5, "deaths": 1.9, "healing":   1, "assists": 2.2, "backstabs": 1, "headshots": 1, "captures": 0.4, "defenses": 0.9, "destruction": 0.5, "invuns": 1, "teleports": 1},
    },
    "Demoman": {
        "mu":    {"damage": 4167, "kills": 8.8, "deaths": 6.9, "healing":   0, "assists": 7.5, "backstabs": 0, "headshots": 0, "captures": 0.5, "defenses": 2.4, "destruction": 1.6, "invuns": 0, "teleports": 0},
        "sigma": {"damage": 1033, "kills": 2.9, "deaths": 1.7, "healing":   1, "assists": 2.6, "backstabs": 1, "headshots": 1, "captures": 0.3, "defenses": 1.2, "destruction": 0.7, "invuns": 1, "teleports": 1},
    },
    "Heavy": {
        "mu":    {"damage": 3600, "kills": 7.7, "deaths": 4.9, "healing": 483, "assists": 4.3, "backstabs": 0, "headshots": 0, "captures": 0.4, "defenses": 1.8, "destruction": 0.5, "invuns": 0, "teleports": 0},
        "sigma": {"damage":  833, "kills": 2.4, "deaths": 1.2, "healing": 193, "assists": 1.5, "backstabs": 1, "headshots": 1, "captures": 0.2, "defenses": 0.8, "destruction": 0.3, "invuns": 1, "teleports": 1},
    },
    "Engineer": {
        "mu":    {"damage": 1733, "kills": 5.1, "deaths": 3.9, "healing": 1400, "assists": 3.2, "backstabs": 0, "headshots": 0, "captures": 0.4, "defenses": 2.8, "destruction": 0.6, "invuns": 0, "teleports": 20.0},
        "sigma": {"damage":  600, "kills": 2.7, "deaths": 1.0, "healing":  467, "assists": 1.5, "backstabs": 1, "headshots": 1, "captures": 0.3, "defenses": 1.4, "destruction": 0.4, "invuns": 1, "teleports":  10.0},
    },
    "Medic": {
        "mu":    {"damage":  367, "kills": 0.5, "deaths": 2.9, "healing": 10833, "assists": 10.4, "backstabs": 0, "headshots": 0, "captures": 0.3, "defenses": 0.4, "destruction": 0.1, "invuns": 5.0, "teleports": 0},
        "sigma": {"damage":  127, "kills": 0.4, "deaths": 0.7, "healing":  2167, "assists":  2.8, "backstabs": 1, "headshots": 1, "captures": 0.2, "defenses": 0.3, "destruction": 0.1, "invuns": 1.5, "teleports": 1},
    },
    "Sniper": {
        "mu":    {"damage": 2067, "kills": 6.2, "deaths": 4.1, "healing":   0, "assists": 1.6, "backstabs": 0, "headshots": 4.6, "captures": 0.2, "defenses": 1.3, "destruction": 0.3, "invuns": 0, "teleports": 0},
        "sigma": {"damage":  533, "kills": 2.3, "deaths": 1.1, "healing":   1, "assists": 0.7, "backstabs": 1, "headshots": 1.7, "captures": 0.1, "defenses": 0.6, "destruction": 0.2, "invuns": 1, "teleports": 1},
    },
    "Spy": {
        "mu":    {"damage": 1033, "kills": 4.9, "deaths": 5.8, "healing":   0, "assists": 1.2, "backstabs": 3.5, "headshots": 0.5, "captures": 0.4, "defenses": 0.4, "destruction": 1.7, "invuns": 0, "teleports": 0},
        "sigma": {"damage":  317, "kills": 2.1, "deaths": 1.4, "healing":   1, "assists": 0.6, "backstabs": 1.6, "headshots": 0.4, "captures": 0.2, "defenses": 0.2, "destruction": 0.8, "invuns": 1, "teleports": 1},
    },
    "Unknown": {
        "mu":    {"damage": 0, "kills": 0, "deaths": 0, "healing": 0, "assists": 0, "backstabs": 0, "headshots": 0, "captures": 0, "defenses": 0, "destruction": 0, "invuns": 0, "teleports": 0},
        "sigma": {"damage": 1, "kills": 1, "deaths": 1, "healing": 1, "assists": 1, "backstabs": 1, "headshots": 1, "captures": 1, "defenses": 1, "destruction": 1, "invuns": 1, "teleports": 1},
    },
}

# Offensive / Defensive weight breakdown per class.
# OBPM = Σ offensive_w * Z  (damage, kills, backstabs, headshots, destruction)
# DBPM = Σ defensive_w * Z  (deaths negative, healing, assists, captures, defenses)
# Weights within each class should be calibrated to taste; the relative
# magnitudes determine how much each stat moves the needle.
CLASS_WEIGHTS: dict[str, dict[str, float]] = {
    #              dmg    kills  deaths  heal   asst   bstab  hshot  caps   defs   destr  invuns  teles
    "Scout":    {"damage": 0.25, "kills": 0.35, "deaths": -0.20, "healing": 0.05, "assists": 0.05, "backstabs": 0.00, "headshots": 0.00, "captures": 0.15, "defenses": 0.01, "destruction": 0.05, "invuns": 0.00, "teleports": 0.00},
    "Soldier":  {"damage": 0.35, "kills": 0.30, "deaths": -0.15, "healing": 0.05, "assists": 0.05, "backstabs": 0.00, "headshots": 0.00, "captures": 0.10, "defenses": 0.10, "destruction": 0.10, "invuns": 0.00, "teleports": 0.00},
    "Pyro":     {"damage": 0.20, "kills": 0.20, "deaths": -0.20, "healing": 0.05, "assists": 0.15, "backstabs": 0.00, "headshots": 0.00, "captures": 0.05, "defenses": 0.05, "destruction": 0.03, "invuns": 0.00, "teleports": 0.00},
    "Demoman":  {"damage": 0.40, "kills": 0.25, "deaths": -0.40, "healing": 0.05, "assists": 0.05, "backstabs": 0.00, "headshots": 0.00, "captures": 0.05, "defenses": 0.10, "destruction": 0.15, "invuns": 0.00, "teleports": 0.00},
    "Heavy":    {"damage": 0.30, "kills": 0.20, "deaths": -0.30, "healing": 0.10, "assists": 0.15, "backstabs": 0.00, "headshots": 0.00, "captures": 0.05, "defenses": 0.10, "destruction": 0.07, "invuns": 0.00, "teleports": 0.00},
    "Engineer": {"damage": 0.15, "kills": 0.10, "deaths": -0.20, "healing": 0.10, "assists": 0.05, "backstabs": 0.00, "headshots": 0.00, "captures": 0.05, "defenses": 0.10, "destruction": 0.03, "invuns": 0.00, "teleports": 0.45},
    "Medic":    {"damage": 0.02, "kills": 0.03, "deaths": -0.80, "healing": 0.55, "assists": 0.25, "backstabs": 0.00, "headshots": 0.00, "captures": 0.03, "defenses": 0.01, "destruction": 0.01, "invuns": 0.75, "teleports": 0.00},
    "Sniper":   {"damage": 0.15, "kills": 0.35, "deaths": -0.20, "healing": 0.05, "assists": 0.05, "backstabs": 0.00, "headshots": 0.30, "captures": 0.05, "defenses": 0.01, "destruction": 0.05, "invuns": 0.00, "teleports": 0.00},
    "Spy":      {"damage": 0.10, "kills": 0.35, "deaths": -0.20, "healing": 0.05, "assists": 0.05, "backstabs": 0.35, "headshots": 0.15, "captures": 0.05, "defenses": 0.05, "destruction": 0.15, "invuns": 0.00, "teleports": 0.00},
    "Unknown":  {"damage": 0.00, "kills": 0.00, "deaths": -0.00, "healing": 0.00, "assists": 0.00, "backstabs": 0.00, "headshots": 0.00, "captures": 0.00, "defenses": 0.00, "destruction": 0.00, "invuns": 0.00, "teleports": 0.00},
}


@dataclass
class GameState:
    """Mutable state accumulator updated by log events and OCR scrapes."""
    current_class: str = "Unknown"
    # Log-sourced (accurate)
    kills:       int = 0
    deaths:      int = 0
    # OCR-sourced (from scoreboard stats panel regions in vision.py)
    damage:      int = 0
    healing:     int = 0
    assists:     int = 0
    destruction: int = 0
    captures:    int = 0
    defenses:    int = 0
    backstabs:   int = 0
    invuns:      int = 0
    teleports:   int = 0
    headshots:   int = 0
    session_start: float = field(default_factory=time.time)
    last_ocr: Optional[ScoreboardData] = None

    # --- Class-session tracking ---
    # Each class switch snapshots the current stats so BPM is evaluated only
    # against the delta accrued while playing that class.
    class_session_start:        float = field(default_factory=time.time)
    kills_at_class_start:       int = 0
    deaths_at_class_start:      int = 0
    damage_at_class_start:      int = 0
    healing_at_class_start:     int = 0
    assists_at_class_start:     int = 0
    backstabs_at_class_start:   int = 0
    headshots_at_class_start:   int = 0
    captures_at_class_start:    int = 0
    defenses_at_class_start:    int = 0
    destruction_at_class_start: int = 0
    invuns_at_class_start:      int = 0
    teleports_at_class_start:   int = 0

    # Completed class sessions:
    #   (duration_secs, bpm, obpm, dbpm, per_stat_contributions)
    # per_stat_contributions maps stat key -> unclamped w·Z for that segment.
    # The live segment is computed on the fly and merged for display.
    past_sessions: list = field(default_factory=list)

    def active_seconds(self) -> float:
        return max(1.0, time.time() - self.session_start)

    def class_session_seconds(self) -> float:
        return max(1.0, time.time() - self.class_session_start)

    def start_class_session(self) -> None:
        """Snapshot current stats as the baseline for the new class session."""
        self.class_session_start        = time.time()
        self.kills_at_class_start       = self.kills
        self.deaths_at_class_start      = self.deaths
        self.damage_at_class_start      = self.damage
        self.healing_at_class_start     = self.healing
        self.assists_at_class_start     = self.assists
        self.backstabs_at_class_start   = self.backstabs
        self.headshots_at_class_start   = self.headshots
        self.captures_at_class_start    = self.captures
        self.defenses_at_class_start    = self.defenses
        self.destruction_at_class_start = self.destruction
        self.invuns_at_class_start      = self.invuns
        self.teleports_at_class_start   = self.teleports

    def reset_session(self) -> None:
        self.__init__()  # type: ignore[misc]


def _zscore(value: float, mu: float, sigma: float) -> float:
    if sigma <= 0:
        return 0.0
    return (value - mu) / sigma


def _session_stat_contributions(
    cls: str,
    kill_delta: int, death_delta: int, dmg_delta: int, heal_delta: int,
    asst_delta: int, bstab_delta: int, hshot_delta: int,
    caps_delta: int, defs_delta: int, destr_delta: int,
    invuns_delta: int, teles_delta: int,
    duration: float,
) -> dict[str, float]:
    """Per-stat weighted Z contributions for one class segment (not clamped)."""
    tf = 600.0 / max(1.0, duration)
    baseline_cls = cls if cls in CLASS_BASELINES else "Unknown"
    mu = CLASS_BASELINES[baseline_cls]["mu"]
    sigma = CLASS_BASELINES[baseline_cls]["sigma"]
    w = CLASS_WEIGHTS.get(baseline_cls, CLASS_WEIGHTS["Unknown"])

    def z(delta: int, key: str) -> float:
        return _zscore(delta * tf, mu[key], sigma[key])

    return {
        "damage": w["damage"] * z(dmg_delta, "damage"),
        "kills": w["kills"] * z(kill_delta, "kills"),
        "backstabs": w["backstabs"] * z(bstab_delta, "backstabs"),
        "headshots": w["headshots"] * z(hshot_delta, "headshots"),
        "destruction": w["destruction"] * z(destr_delta, "destruction"),
        "deaths": w["deaths"] * z(death_delta, "deaths"),
        "healing": w["healing"] * z(heal_delta, "healing"),
        "assists": w["assists"] * z(asst_delta, "assists"),
        "captures": w["captures"] * z(caps_delta, "captures"),
        "defenses": w["defenses"] * z(defs_delta, "defenses"),
        "invuns": w["invuns"] * z(invuns_delta, "invuns"),
        "teleports": w["teleports"] * z(teles_delta, "teleports"),
    }


def _session_bpm(
    cls: str,
    kill_delta: int, death_delta: int, dmg_delta: int, heal_delta: int,
    asst_delta: int, bstab_delta: int, hshot_delta: int,
    caps_delta: int, defs_delta: int, destr_delta: int,
    invuns_delta: int, teles_delta: int,
    duration: float,
) -> tuple[float, float, float]:
    """Compute (bpm, obpm, dbpm) for a single class session's stat deltas."""
    clamp = lambda v: max(-9.9, min(9.9, v))
    c = _session_stat_contributions(
        cls,
        kill_delta,
        death_delta,
        dmg_delta,
        heal_delta,
        asst_delta,
        bstab_delta,
        hshot_delta,
        caps_delta,
        defs_delta,
        destr_delta,
        invuns_delta,
        teles_delta,
        duration,
    )
    obpm = c["damage"] + c["kills"] + c["backstabs"] + c["headshots"] + c["destruction"]
    dbpm = (
        c["deaths"]
        + c["healing"]
        + c["assists"]
        + c["captures"]
        + c["defenses"]
        + c["invuns"]
        + c["teleports"]
    )
    return clamp(obpm + dbpm), clamp(obpm), clamp(dbpm)


def _current_class_stat_deltas(state: GameState) -> tuple[int, ...]:
    """Deltas since the current class session began (order matches _session_bpm args)."""
    return (
        state.kills - state.kills_at_class_start,
        state.deaths - state.deaths_at_class_start,
        state.damage - state.damage_at_class_start,
        state.healing - state.healing_at_class_start,
        state.assists - state.assists_at_class_start,
        state.backstabs - state.backstabs_at_class_start,
        state.headshots - state.headshots_at_class_start,
        state.captures - state.captures_at_class_start,
        state.defenses - state.defenses_at_class_start,
        state.destruction - state.destruction_at_class_start,
        state.invuns - state.invuns_at_class_start,
        state.teleports - state.teleports_at_class_start,
    )


def aggregate_bpm_stat_contributions(state: GameState) -> dict[str, float]:
    """
    Time-weighted average of each stat's weighted-Z contribution across class segments.

    Uses the same segment durations as BPM; per-segment contributions are unclamped
    (overall BPM still applies ±9.9 clamp per segment before averaging).
    """
    segments: list[tuple[float, dict[str, float]]] = []
    for row in state.past_sessions:
        if len(row) >= 5:
            dur, _, _, _, contribs = row[0], row[1], row[2], row[3], row[4]
        else:
            dur = row[0]
            contribs = {k: 0.0 for k in _BPM_STAT_KEYS}
        segments.append((dur, contribs))

    d = _current_class_stat_deltas(state)
    if any(d):
        curr_dur = state.class_session_seconds()
        c = _session_stat_contributions(state.current_class, *d, curr_dur)
        segments.append((curr_dur, c))

    if not segments:
        return {k: 0.0 for k in _BPM_STAT_KEYS}

    total = sum(seg_d for seg_d, _ in segments)
    if total <= 0:
        return {k: 0.0 for k in _BPM_STAT_KEYS}

    acc = {k: 0.0 for k in _BPM_STAT_KEYS}
    for seg_d, contribs in segments:
        for k in _BPM_STAT_KEYS:
            acc[k] += seg_d * contribs.get(k, 0.0)
    for k in _BPM_STAT_KEYS:
        acc[k] /= total
    return acc


def top_bpm_stat_contributors(
    avg_contribs: dict[str, float], n: int = 3
) -> tuple[list[tuple[str, float]], list[tuple[str, float]]]:
    """Return up to n stats with largest positive and largest negative contributions."""
    pos = sorted(
        ((k, v) for k, v in avg_contribs.items() if v > 0),
        key=lambda kv: kv[1],
        reverse=True,
    )[:n]
    neg = sorted(((k, v) for k, v in avg_contribs.items() if v < 0), key=lambda kv: kv[1])[
        :n
    ]
    return pos, neg


def _format_contributor_column(items: list[tuple[str, float]], n: int) -> str:
    lines = [f"{_STAT_LABELS[k]}  {_sign(v)}" for k, v in items[:n]]
    while len(lines) < n:
        lines.append("—")
    return "\n".join(lines[:n])


def calculate_bpm(state: GameState) -> tuple[float, float, float]:
    """
    Returns (BPM, OBPM, DBPM) as a time-weighted average across all class sessions.

    Each class session contributes proportionally to the time spent playing it.
    Example: 10 min Medic at +10 BPM + 10 min Soldier at 0 BPM = +5 BPM overall.

    The current session contributes only once it has accrued at least one stat
    event, so switching class never instantly changes the displayed BPM.
    """
    d = _current_class_stat_deltas(state)
    has_current = any(d)

    sessions: list[tuple[float, float, float, float]] = []
    for row in state.past_sessions:
        dur, b, o, db = row[0], row[1], row[2], row[3]
        sessions.append((dur, b, o, db))

    if has_current:
        curr_dur = state.class_session_seconds()
        curr_bpm, curr_obpm, curr_dbpm = _session_bpm(
            state.current_class,
            *d,
            curr_dur,
        )
        sessions.append((curr_dur, curr_bpm, curr_obpm, curr_dbpm))

    if not sessions:
        return 0.0, 0.0, 0.0

    total = sum(dur for dur, *_ in sessions)
    if total <= 0:
        return 0.0, 0.0, 0.0

    bpm = sum(dur * b for dur, b, _o, _db in sessions) / total
    obpm = sum(dur * o for dur, _b, o, _db in sessions) / total
    dbpm = sum(dur * db for dur, _b, _o, db in sessions) / total

    clamp = lambda v: max(-9.9, min(9.9, v))
    return clamp(bpm), clamp(obpm), clamp(dbpm)


# ---------------------------------------------------------------------------
# Background thread: keyboard Tab watcher
# ---------------------------------------------------------------------------
class TabWatcher(QThread):
    """Emits tab_pressed when Tab is pressed, tab_released when Tab is released."""
    tab_pressed  = pyqtSignal()
    tab_released = pyqtSignal()

    def run(self) -> None:
        try:
            import keyboard
            def _on_press(e):
                # #region agent log
                import json, time as _t
                from pathlib import Path
                _p = Path(__file__).parent / "debug-32527d.log"
                _entry = {"sessionId":"32527d","timestamp":int(_t.time()*1000),
                          "location":"app.py:TabWatcher","message":"tab_pressed fired",
                          "data":{"event_time_ms": int(_t.time()*1000)}, "hypothesisId":"H-A"}
                with open(_p,"a",encoding="utf-8") as _f: _f.write(json.dumps(_entry)+"\n")
                # #endregion
                self.tab_pressed.emit()
            def _on_release(e):
                # #region agent log
                import json, time as _t
                from pathlib import Path
                _p = Path(__file__).parent / "debug-32527d.log"
                _entry = {"sessionId":"32527d","timestamp":int(_t.time()*1000),
                          "location":"app.py:TabWatcher","message":"tab_released fired",
                          "data":{"event_time_ms": int(_t.time()*1000)}, "hypothesisId":"H-A"}
                with open(_p,"a",encoding="utf-8") as _f: _f.write(json.dumps(_entry)+"\n")
                # #endregion
                self.tab_released.emit()
            keyboard.on_press_key("tab", _on_press)
            keyboard.on_release_key("tab", _on_release)
            keyboard.wait()  # blocks until thread is terminated
        except ImportError:
            pass  # keyboard library not available — fallback to timer only
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Background thread: OCR scrape worker
# ---------------------------------------------------------------------------
class OcrWorker(QThread):
    """Runs a single OCR scrape off the main thread."""
    result_ready = pyqtSignal(object)   # ScoreboardData

    def __init__(self, scraper: ScoreboardScraper, parent=None) -> None:
        super().__init__(parent)
        self._scraper = scraper

    def run(self) -> None:
        # #region agent log
        import json, time as _t
        from pathlib import Path
        _p = Path(__file__).parent / "debug-32527d.log"
        _entry = {"sessionId":"32527d","timestamp":int(_t.time()*1000),
                  "location":"app.py:OcrWorker.run","message":"OCR screenshot starts",
                  "data":{"screenshot_time_ms": int(_t.time()*1000)}, "hypothesisId":"H-A,H-C"}
        with open(_p,"a",encoding="utf-8") as _f: _f.write(json.dumps(_entry)+"\n")
        # #endregion
        data = self._scraper.scrape()
        # #region agent log
        _entry2 = {"sessionId":"32527d","timestamp":int(_t.time()*1000),
                   "location":"app.py:OcrWorker.run","message":"OCR scrape result",
                   "data":{"success": data.success, "damage": data.damage, "healing": data.healing,
                           "assists": data.assists, "destruction": data.destruction,
                           "captures": data.captures, "defenses": data.defenses,
                           "backstabs": data.backstabs, "invuns": data.invuns,
                           "teleports": data.teleports, "headshots": data.headshots}, "hypothesisId":"H-B,H-D"}
        with open(_p,"a",encoding="utf-8") as _f: _f.write(json.dumps(_entry2)+"\n")
        # #endregion
        self.result_ready.emit(data)


# ---------------------------------------------------------------------------
# Colour helpers
# ---------------------------------------------------------------------------
def _bpm_color(value: float) -> str:
    """Return a CSS hex colour: green for positive, red for negative, white near 0."""
    if value > 1.5:
        return "#00e676"   # bright green
    if value > 0.5:
        return "#69f0ae"   # soft green
    if value < -1.5:
        return "#ff1744"   # bright red
    if value < -0.5:
        return "#ff6e6e"   # soft red
    return "#e0e0e0"        # neutral white-grey


def _sign(v: float) -> str:
    return f"+{v:.2f}" if v >= 0 else f"{v:.2f}"


# ---------------------------------------------------------------------------
# Stat card widget
# ---------------------------------------------------------------------------
class StatCard(QFrame):
    """A labelled numeric card used in the stat grid."""

    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.Box)
        self.setStyleSheet(
            "QFrame { background: #1e1e2e; border: 1px solid #44475a; border-radius: 6px; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(2)

        self._title = QLabel(title)
        self._title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._title.setStyleSheet("color: #6272a4; font-size: 11px; font-weight: bold; border: none;")

        self._value = QLabel("—")
        self._value.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._value.setStyleSheet("color: #f8f8f2; font-size: 22px; font-weight: bold; border: none;")

        layout.addWidget(self._title)
        layout.addWidget(self._value)

    def set_value(self, text: str, color: str = "#f8f8f2") -> None:
        self._value.setText(text)
        self._value.setStyleSheet(
            f"color: {color}; font-size: 22px; font-weight: bold; border: none;"
        )


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------
class MainWindow(QMainWindow):
    # Signals used to push data from background threads onto the UI thread
    _log_event_signal  = pyqtSignal(object)    # LogEvent
    _ocr_result_signal = pyqtSignal(object)    # ScoreboardData

    def __init__(self, player_name: str = "", log_path: Path = DEFAULT_LOG_PATH) -> None:
        super().__init__()
        self._player_name = player_name
        self._log_path    = log_path
        self._state       = GameState()
        self._log_feed: deque[str] = deque(maxlen=100)

        self._setup_ui()
        self._apply_global_stylesheet()
        self._setup_monitor()
        self._setup_vision()
        self._setup_keyboard()
        self._setup_timers()

        # Connect cross-thread signals
        self._log_event_signal.connect(self._on_log_event)
        self._ocr_result_signal.connect(self._on_ocr_result)

        self._refresh_display()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _setup_ui(self) -> None:
        self.setWindowTitle("TF2 BPM Tracker")
        self.resize(820, 640)
        self.setMinimumSize(640, 480)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 12, 12, 8)
        root.setSpacing(10)

        # ── Header bar ────────────────────────────────────────────────
        header = QHBoxLayout()
        self._class_label = QLabel("Class: Unknown")
        self._class_label.setStyleSheet("color: #ff79c6; font-size: 14px; font-weight: bold;")
        self._player_label = QLabel(f"Player: {self._player_name or 'Not set'}")
        self._player_label.setStyleSheet("color: #8be9fd; font-size: 13px;")
        self._time_label = QLabel("Time: 0:00")
        self._time_label.setStyleSheet("color: #6272a4; font-size: 13px;")
        header.addWidget(self._class_label)
        header.addStretch()
        header.addWidget(self._player_label)
        header.addStretch()
        header.addWidget(self._time_label)
        root.addLayout(header)

        # ── BPM centre display ────────────────────────────────────────
        bpm_frame = QFrame()
        bpm_frame.setFrameShape(QFrame.Shape.Box)
        bpm_frame.setStyleSheet(
            "QFrame { background: #12121f; border: 2px solid #6272a4; border-radius: 10px; }"
        )
        bpm_outer = QVBoxLayout(bpm_frame)
        bpm_outer.setContentsMargins(16, 14, 16, 12)
        bpm_outer.setSpacing(10)

        bpm_layout = QHBoxLayout()
        bpm_layout.setSpacing(30)

        # OBPM
        obpm_col = QVBoxLayout()
        self._obpm_title = QLabel("OBPM")
        self._obpm_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._obpm_title.setStyleSheet("color: #ff9966; font-size: 13px; font-weight: bold;")
        self._obpm_val = QLabel("+0.00")
        self._obpm_val.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._obpm_val.setStyleSheet("color: #e0e0e0; font-size: 34px; font-weight: bold;")
        obpm_col.addWidget(self._obpm_title)
        obpm_col.addWidget(self._obpm_val)

        # Divider
        div_l = QFrame()
        div_l.setFrameShape(QFrame.Shape.VLine)
        div_l.setStyleSheet("color: #44475a;")

        # Total BPM
        bpm_col = QVBoxLayout()
        bpm_title = QLabel("BPM")
        bpm_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bpm_title.setStyleSheet("color: #bd93f9; font-size: 15px; font-weight: bold; letter-spacing: 3px;")
        self._bpm_val = QLabel("+0.00")
        self._bpm_val.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._bpm_val.setStyleSheet("color: #f8f8f2; font-size: 54px; font-weight: bold;")
        bpm_col.addWidget(bpm_title)
        bpm_col.addWidget(self._bpm_val)

        # Divider
        div_r = QFrame()
        div_r.setFrameShape(QFrame.Shape.VLine)
        div_r.setStyleSheet("color: #44475a;")

        # DBPM
        dbpm_col = QVBoxLayout()
        self._dbpm_title = QLabel("DBPM")
        self._dbpm_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._dbpm_title.setStyleSheet("color: #66ccff; font-size: 13px; font-weight: bold;")
        self._dbpm_val = QLabel("+0.00")
        self._dbpm_val.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._dbpm_val.setStyleSheet("color: #e0e0e0; font-size: 34px; font-weight: bold;")
        dbpm_col.addWidget(self._dbpm_title)
        dbpm_col.addWidget(self._dbpm_val)

        bpm_layout.addLayout(obpm_col)
        bpm_layout.addWidget(div_l)
        bpm_layout.addLayout(bpm_col, stretch=1)
        bpm_layout.addWidget(div_r)
        bpm_layout.addLayout(dbpm_col)

        bpm_outer.addLayout(bpm_layout)

        contrib_row = QHBoxLayout()
        contrib_row.setSpacing(28)
        pos_wrap = QVBoxLayout()
        pos_title = QLabel("Top +BPM (stats)")
        pos_title.setStyleSheet("color: #6272a4; font-size: 10px; font-weight: bold;")
        self._contrib_pos_col = QLabel("—\n—\n—")
        self._contrib_pos_col.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._contrib_pos_col.setStyleSheet(
            "color: #69f0ae; font-size: 11px; font-family: Consolas, 'Courier New', monospace;"
        )
        pos_wrap.addWidget(pos_title)
        pos_wrap.addWidget(self._contrib_pos_col)

        neg_wrap = QVBoxLayout()
        neg_title = QLabel("Top −BPM (stats)")
        neg_title.setStyleSheet("color: #6272a4; font-size: 10px; font-weight: bold;")
        self._contrib_neg_col = QLabel("—\n—\n—")
        self._contrib_neg_col.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self._contrib_neg_col.setStyleSheet(
            "color: #ff6e6e; font-size: 11px; font-family: Consolas, 'Courier New', monospace;"
        )
        neg_wrap.addWidget(neg_title)
        neg_wrap.addWidget(self._contrib_neg_col)

        contrib_row.addLayout(pos_wrap, stretch=1)
        contrib_row.addLayout(neg_wrap, stretch=1)
        bpm_outer.addLayout(contrib_row)

        root.addWidget(bpm_frame)

        # ── Stat grid (2 rows × 7) ────────────────────────────────────
        grid = QGridLayout()
        grid.setSpacing(6)
        # Row 0 — primary combat stats
        self._card_kills   = StatCard("KILLS")
        self._card_deaths  = StatCard("DEATHS")
        self._card_kd      = StatCard("K/D")
        self._card_damage  = StatCard("DAMAGE")
        self._card_dpm     = StatCard("DPM")
        self._card_healing = StatCard("HEALING")
        self._card_assists  = StatCard("ASSISTS")
        # Row 1 — support / class-specific stats
        self._card_destruct = StatCard("DESTRUCT")
        self._card_captures = StatCard("CAPTURES")
        self._card_defenses = StatCard("DEFENSES")
        self._card_bstabs   = StatCard("BACKSTABS")
        self._card_invuns   = StatCard("INVUNS")
        self._card_teles    = StatCard("TELEPORTS")
        self._card_hshots   = StatCard("HEADSHOTS")

        for col, card in enumerate([
            self._card_kills, self._card_deaths, self._card_kd,
            self._card_damage, self._card_dpm, self._card_healing,
            self._card_assists,
        ]):
            grid.addWidget(card, 0, col)

        for col, card in enumerate([
            self._card_destruct, self._card_captures, self._card_defenses,
            self._card_bstabs, self._card_invuns, self._card_teles,
            self._card_hshots,
        ]):
            grid.addWidget(card, 1, col)

        root.addLayout(grid)

        # ── Class selector + player name input ────────────────────────
        controls = QHBoxLayout()
        controls.setSpacing(8)

        cls_label = QLabel("Class:")
        cls_label.setStyleSheet("color: #8be9fd; font-size: 12px;")
        self._cls_combo = QComboBox()
        self._cls_combo.addItems([
            "Unknown", "Scout", "Soldier", "Pyro", "Demoman",
            "Heavy", "Engineer", "Medic", "Sniper", "Spy",
        ])
        self._cls_combo.setFixedWidth(110)
        self._cls_combo.currentTextChanged.connect(self._on_class_changed)

        player_label = QLabel("Player name:")
        player_label.setStyleSheet("color: #8be9fd; font-size: 12px;")
        self._player_input = QLineEdit(self._player_name)
        self._player_input.setPlaceholderText("Your in-game name…")
        self._player_input.setToolTip(
            "Must match the name shown in console.log kill lines. "
            "Press Enter or click elsewhere to apply."
        )
        self._player_input.setFixedWidth(180)
        # Apply name when Enter is pressed or focus leaves the field (Return alone was easy to miss).
        self._player_input.editingFinished.connect(self._on_player_name_changed)

        reset_btn = QPushButton("Reset Session")
        reset_btn.clicked.connect(self._on_reset)

        controls.addWidget(cls_label)
        controls.addWidget(self._cls_combo)
        controls.addSpacing(12)
        controls.addWidget(player_label)
        controls.addWidget(self._player_input)
        controls.addSpacing(12)
        controls.addWidget(reset_btn)
        controls.addStretch()
        root.addLayout(controls)

        # ── OCR crop-offset row ───────────────────────────────────────
        ocr_row = QHBoxLayout()
        ocr_row.setSpacing(6)
        ocr_lbl = QLabel("OCR crop offset:")
        ocr_lbl.setStyleSheet("color: #6272a4; font-size: 11px;")
        ocr_row.addWidget(ocr_lbl)

        for axis, tip in (("X", "Shift crop left (−) or right (+)"),
                          ("Y", "Shift crop up (−) or down (+)"),
                          ("W", "Widen (+) or narrow (−) the captured area"),
                          ("H", "Taller (+) or shorter (−) the captured area")):
            lbl = QLabel(f"{axis}:")
            lbl.setStyleSheet("color: #8be9fd; font-size: 11px;")
            spin = QLineEdit("0")
            spin.setFixedWidth(46)
            spin.setPlaceholderText("0")
            spin.setToolTip(tip)
            spin.setStyleSheet(
                "QLineEdit { font-size: 11px; padding: 1px 4px; "
                "background: #282a36; color: #f8f8f2; border: 1px solid #44475a; border-radius: 3px; }"
            )
            ocr_row.addWidget(lbl)
            ocr_row.addWidget(spin)
            setattr(self, f"_ocr_offset_{axis.lower()}", spin)

        apply_btn = QPushButton("Apply")
        apply_btn.setFixedWidth(52)
        apply_btn.clicked.connect(self._apply_ocr_offsets)
        ocr_row.addWidget(apply_btn)

        preview_btn = QPushButton("Preview Crop")
        preview_btn.setFixedWidth(90)
        preview_btn.setToolTip(
            "Screenshot the TF2 window and draw the current crop regions on it.\n"
            "Adjust X/Y/W/H offsets then click Apply before previewing."
        )
        preview_btn.clicked.connect(self._show_ocr_preview)
        ocr_row.addWidget(preview_btn)

        self._countdown_btn = QPushButton("Preview in 5s")
        self._countdown_btn.setFixedWidth(96)
        self._countdown_btn.setToolTip(
            "Gives you 5 seconds to alt-tab back to TF2 and hold Tab\n"
            "before the screenshot fires automatically."
        )
        self._countdown_btn.clicked.connect(self._start_preview_countdown)
        ocr_row.addWidget(self._countdown_btn)
        ocr_row.addStretch()
        root.addLayout(ocr_row)

        # ── Live log feed ─────────────────────────────────────────────
        feed_group = QGroupBox("Live Event Feed  (last 5 events)")
        feed_group.setStyleSheet(
            "QGroupBox { color: #6272a4; font-size: 11px; border: 1px solid #44475a; "
            "border-radius: 6px; margin-top: 8px; padding-top: 4px; }"
            "QGroupBox::title { subcontrol-origin: margin; left: 8px; }"
        )
        feed_layout = QVBoxLayout(feed_group)
        feed_layout.setContentsMargins(6, 4, 6, 4)
        self._feed_list = QListWidget()
        self._feed_list.setMaximumHeight(120)
        self._feed_list.setStyleSheet(
            "QListWidget { background: #0d0d1a; border: none; font-size: 12px; color: #f8f8f2; }"
            "QListWidget::item { padding: 2px 4px; }"
        )
        feed_layout.addWidget(self._feed_list)
        root.addWidget(feed_group)

        # ── Status bar ────────────────────────────────────────────────
        sb = QStatusBar()
        sb.setStyleSheet("color: #6272a4; font-size: 11px;")
        self.setStatusBar(sb)
        self._ocr_status = QLabel("OCR: not yet triggered")
        self._watcher_status = QLabel("Log watcher: starting…")
        sb.addPermanentWidget(self._ocr_status)
        sb.addWidget(self._watcher_status)

    # ------------------------------------------------------------------
    # Stylesheet
    # ------------------------------------------------------------------
    def _apply_global_stylesheet(self) -> None:
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #1a1a2e;
                color: #f8f8f2;
                font-family: "Segoe UI", Arial, sans-serif;
            }
            QPushButton {
                background: #282a36;
                color: #f8f8f2;
                border: 1px solid #44475a;
                border-radius: 4px;
                padding: 4px 12px;
                font-size: 12px;
            }
            QPushButton:hover  { background: #44475a; }
            QPushButton:pressed{ background: #6272a4; }
            QComboBox {
                background: #282a36;
                color: #f8f8f2;
                border: 1px solid #44475a;
                border-radius: 4px;
                padding: 2px 6px;
                font-size: 12px;
            }
            QComboBox QAbstractItemView { background: #282a36; color: #f8f8f2; }
            QLineEdit {
                background: #282a36;
                color: #f8f8f2;
                border: 1px solid #44475a;
                border-radius: 4px;
                padding: 2px 6px;
                font-size: 12px;
            }
            QScrollBar:vertical {
                background: #1a1a2e; width: 8px; border: none;
            }
            QScrollBar::handle:vertical {
                background: #44475a; border-radius: 4px; min-height: 20px;
            }
        """)

    # ------------------------------------------------------------------
    # Backend setup
    # ------------------------------------------------------------------
    def _setup_monitor(self) -> None:
        self._parser = TF2LogParser(player_name=self._player_name)
        self._parser.on_event(lambda e: self._log_event_signal.emit(e))

        self._watcher = LogWatcher(self._parser, self._log_path)
        ok = self._watcher.start()

        if ok:
            log_exists = self._watcher.log_exists
            if log_exists:
                status = f"Log watcher: active — {self._log_path}"
            else:
                status = ("Log watcher: watching (console.log not yet created — "
                          "add 'con_logfile console.log' to autoexec.cfg and restart TF2)")
        else:
            status = f"Log watcher: TF2 directory not found at {self._log_path.parent}"
        # #region agent log
        _dbg_app("monitor setup", {"ok": ok, "log_exists": self._watcher.log_exists,
                 "path": str(self._log_path)}, "H-A")
        # #endregion
        self._watcher_status.setText(status)

    def _setup_vision(self) -> None:
        self._scraper = ScoreboardScraper()
        if not self._scraper.available:
            self._ocr_status.setText("OCR: unavailable (install pytesseract + pygetwindow)")

    def _setup_keyboard(self) -> None:
        self._tab_held = False          # tracks whether Tab is currently down
        self._ocr_armed = False         # OCR timer has been scheduled this press
        self._tab_watcher = TabWatcher()
        self._tab_watcher.tab_pressed.connect(self._on_tab_pressed)
        self._tab_watcher.tab_released.connect(self._on_tab_released)
        self._tab_watcher.start()

    def _setup_timers(self) -> None:
        # BPM refresh every second
        self._display_timer = QTimer(self)
        self._display_timer.timeout.connect(self._refresh_display)
        self._display_timer.start(1000)

        # Poll the log file every 500 ms as a fallback in case watchdog events
        # are not delivered (buffered writes, some AV products, etc.)
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_log)
        self._poll_timer.start(500)

        # Watcher status refresh every 5 s (picks up when console.log is created)
        self._status_timer = QTimer(self)
        self._status_timer.timeout.connect(self._refresh_watcher_status)
        self._status_timer.start(5_000)

        # OCR fires only on Tab release — no automatic 30-second poll

    @pyqtSlot()
    def _poll_log(self) -> None:
        self._watcher.poll()

    @pyqtSlot()
    def _refresh_watcher_status(self) -> None:
        if self._watcher.log_exists:
            self._watcher_status.setText(f"Log watcher: active — {self._log_path}")
        else:
            self._watcher_status.setText(
                "Log watcher: waiting for console.log "
                "(add 'con_logfile console.log' to autoexec.cfg)"
            )

    # ------------------------------------------------------------------
    # Slots — called on the main thread
    # ------------------------------------------------------------------
    @pyqtSlot(object)
    def _on_log_event(self, event: LogEvent) -> None:
        s = self._state

        # #region agent log
        _dbg_app("event received", {"kind": event.kind, "actor": event.actor,
                 "target": event.target, "value": event.value,
                 "state_before": {"kills": s.kills, "deaths": s.deaths,
                                  "damage": s.damage, "healing": s.healing}}, "H-B")
        # #endregion

        if event.kind == "kill":
            s.kills += 1
        elif event.kind in ("death", "suicide"):
            s.deaths += 1
        elif event.kind == "damage":
            s.damage += event.value
        elif event.kind == "heal":
            s.healing += event.value

        self._push_feed(event.display_text(), event.kind)
        self._refresh_display()

    @pyqtSlot(object)
    def _on_ocr_result(self, data: ScoreboardData) -> None:
        if not data.success:
            self._ocr_status.setText("OCR: no data (is scoreboard open?)")
            return

        s = self._state
        cls = s.current_class

        # Stats that only apply to specific classes — skip OCR update for others.
        _class_gated: dict[str, tuple[str, ...]] = {
            "invuns":    ("Medic",),
            "teleports": ("Engineer",),
            "headshots": ("Sniper", "Spy"),
            "backstabs": ("Spy",),
        }

        # Scoreboard OCR fields only — kills/deaths are driven by console.log (monitor.py).
        _ocr_fields = (
            "damage", "healing", "assists", "destruction",
            "captures", "defenses", "backstabs", "invuns",
            "teleports", "headshots",
        )
        changed = []
        for field_name in _ocr_fields:
            # Skip stat if it doesn't apply to the current class
            if field_name in _class_gated and cls not in _class_gated[field_name]:
                continue
            ocr_val = getattr(data, field_name, None)
            if ocr_val is None:
                continue
            old_val = getattr(s, field_name, 0)
            setattr(s, field_name, ocr_val)
            if ocr_val != old_val:
                changed.append(f"{field_name}:{old_val}→{ocr_val}")
        s.last_ocr = data

        ts = time.strftime("%H:%M:%S")
        self._ocr_status.setText(f"OCR: updated at {ts}")
        summary = "  ".join(changed) if changed else "no changes"
        self._push_feed(f"[OCR] {summary}", "ocr")
        # #region agent log
        import json as _j4, time as _t4
        from pathlib import Path as _P4
        _hg = _class_gated.get("headshots", ())
        _skip_h = "headshots" in _class_gated and cls not in _hg
        with open(_P4(__file__).parent / "debug-b93797.log", "a", encoding="utf-8") as _f4:
            _f4.write(
                _j4.dumps(
                    {
                        "sessionId": "b93797",
                        "timestamp": int(_t4.time() * 1000),
                        "location": "app.py:_on_ocr_result",
                        "message": "OCR merge",
                        "hypothesisId": "H2",
                        "data": {
                            "current_class": cls,
                            "ocr_headshots_read": data.headshots,
                            "kills_deaths_from_console_not_ocr": True,
                            "headshots_skipped_class_gate": _skip_h,
                            "headshots_gate_classes": list(_hg),
                        },
                    }
                )
                + "\n"
            )
        # #endregion
        self._refresh_display()

    @pyqtSlot()
    def _on_tab_pressed(self) -> None:
        """Tab went down — arm OCR to fire after a short delay (scoreboard render time)."""
        if self._tab_held:
            return          # key-repeat, ignore
        self._tab_held = True
        self._ocr_armed = True
        # Fire OCR 400 ms after Tab press so TF2 has time to draw the scoreboard
        QTimer.singleShot(400, self._trigger_ocr)

    @pyqtSlot()
    def _on_tab_released(self) -> None:
        """Tab came up — reset held flag (OCR already fired or was cancelled)."""
        self._tab_held = False
        self._ocr_armed = False

    def _trigger_ocr(self) -> None:
        # #region agent log
        import json, time as _t
        from pathlib import Path
        _p = Path(__file__).parent / "debug-32527d.log"
        _entry = {"sessionId":"32527d","timestamp":int(_t.time()*1000),
                  "location":"app.py:_trigger_ocr","message":"_trigger_ocr called",
                  "data":{"tab_held": self._tab_held, "ocr_armed": self._ocr_armed},
                  "hypothesisId":"H-A"}
        with open(_p,"a",encoding="utf-8") as _f: _f.write(json.dumps(_entry)+"\n")
        # #endregion
        if not self._ocr_armed:
            return          # Tab was released before the 400 ms delay fired
        if not self._scraper.available:
            return
        worker = OcrWorker(self._scraper, parent=self)
        worker.result_ready.connect(self._ocr_result_signal)
        worker.start()
        self._ocr_status.setText("OCR: scraping…")

    @pyqtSlot(str)
    def _on_class_changed(self, cls: str) -> None:
        if cls != self._state.current_class:
            s = self._state
            # Save the outgoing class session before resetting the snapshot
            kill_d   = s.kills       - s.kills_at_class_start
            death_d  = s.deaths      - s.deaths_at_class_start
            dmg_d    = s.damage      - s.damage_at_class_start
            heal_d   = s.healing     - s.healing_at_class_start
            asst_d   = s.assists     - s.assists_at_class_start
            bstab_d  = s.backstabs   - s.backstabs_at_class_start
            hshot_d  = s.headshots   - s.headshots_at_class_start
            caps_d   = s.captures    - s.captures_at_class_start
            defs_d   = s.defenses    - s.defenses_at_class_start
            destr_d  = s.destruction - s.destruction_at_class_start
            invuns_d = s.invuns      - s.invuns_at_class_start
            teles_d  = s.teleports   - s.teleports_at_class_start
            if any([kill_d, death_d, dmg_d, heal_d, asst_d,
                    bstab_d, hshot_d, caps_d, defs_d, destr_d,
                    invuns_d, teles_d]):
                dur = s.class_session_seconds()
                bpm, obpm, dbpm = _session_bpm(
                    s.current_class,
                    kill_d, death_d, dmg_d, heal_d,
                    asst_d, bstab_d, hshot_d,
                    caps_d, defs_d, destr_d,
                    invuns_d, teles_d,
                    dur,
                )
                contribs = _session_stat_contributions(
                    s.current_class,
                    kill_d,
                    death_d,
                    dmg_d,
                    heal_d,
                    asst_d,
                    bstab_d,
                    hshot_d,
                    caps_d,
                    defs_d,
                    destr_d,
                    invuns_d,
                    teles_d,
                    dur,
                )
                s.past_sessions.append((dur, bpm, obpm, dbpm, contribs))
            s.start_class_session()
            self._push_feed(f"Class → {cls} (new BPM session)", "info")
        self._state.current_class = cls
        self._class_label.setText(f"Class: {cls}")
        self._refresh_display()

    @pyqtSlot()
    def _on_player_name_changed(self) -> None:
        name = self._player_input.text().strip()
        self._player_name = name
        self._parser.player_name = name
        self._player_label.setText(f"Player: {name or 'Not set'}")

    @pyqtSlot()
    def _on_reset(self) -> None:
        cls = self._state.current_class
        self._state.reset_session()
        self._state.current_class = cls
        self._feed_list.clear()
        self._log_feed.clear()
        self._push_feed("— Session reset —", "system")
        self._refresh_display()

    @pyqtSlot()
    def _apply_ocr_offsets(self) -> None:
        def _parse(widget) -> float:
            try:
                return float(widget.text())
            except ValueError:
                return 0.0

        dx = _parse(self._ocr_offset_x) / 1920.0
        dy = _parse(self._ocr_offset_y) / 1080.0
        dw = _parse(self._ocr_offset_w) / 1920.0
        dh = _parse(self._ocr_offset_h) / 1080.0
        self._scraper.set_crop_offset(dx, dy, dw, dh)
        self._push_feed(
            f"OCR offsets applied: X={dx:.3f} Y={dy:.3f} W={dw:.3f} H={dh:.3f}",
            "system"
        )

    @pyqtSlot()
    def _show_ocr_preview(self) -> None:
        """Capture the TF2 window and show it with crop regions drawn on it."""
        if not self._scraper.available:
            self._push_feed("OCR preview unavailable (install pytesseract + pygetwindow)", "system")
            return

        # Apply current offset values first
        self._apply_ocr_offsets()

        img = self._scraper.capture_preview()
        if img is None:
            self._push_feed("Preview failed — is TF2 running and visible?", "system")
            return

        # Convert PIL Image → QPixmap
        import io
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        raw = buf.read()
        qimg = QImage.fromData(raw)
        pixmap = QPixmap.fromImage(qimg)

        # Scale down to fit a reasonable dialog (max 1200×700)
        max_w, max_h = 1200, 700
        if pixmap.width() > max_w or pixmap.height() > max_h:
            pixmap = pixmap.scaled(
                max_w, max_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )

        dlg = QDialog(self)
        dlg.setWindowTitle("OCR Crop Preview  —  coloured boxes = active scan regions")
        dlg.setStyleSheet("background: #1a1a2e;")
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(8, 8, 8, 8)

        legend = QLabel(
            "  <span style='color:#ffd740'>■ DAMAGE</span>"
            "  &nbsp;&nbsp;"
            "<span style='color:#40c4ff'>■ HEALING</span>"
            "  &nbsp;&nbsp;"
            "<span style='color:#69f0ae'>■ KILLS (log only)</span>"
            "  &nbsp;&nbsp;"
            "<span style='color:#ff5252'>■ DEATHS (log only)</span>"
        )
        legend.setTextFormat(Qt.TextFormat.RichText)
        legend.setStyleSheet("font-size: 12px; padding: 4px;")
        layout.addWidget(legend)

        scroll = QScrollArea()
        scroll.setWidgetResizable(False)
        img_label = QLabel()
        img_label.setPixmap(pixmap)
        img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        scroll.setWidget(img_label)
        layout.addWidget(scroll)

        hint = QLabel(
            "Adjust X / Y / W / H offset fields, click Apply, then re-open this dialog to verify.\n"
            "X/Y shift the region; W/H expand or shrink it.  Values are in pixels (1920×1080 scale)."
        )
        hint.setStyleSheet("color: #6272a4; font-size: 11px; padding: 4px;")
        layout.addWidget(hint)

        dlg.resize(min(pixmap.width() + 40, max_w + 40),
                   min(pixmap.height() + 120, max_h + 120))
        dlg.exec()

    @pyqtSlot()
    def _start_preview_countdown(self) -> None:
        """Start a 5-second countdown then fire the OCR preview screenshot."""
        self._countdown_btn.setEnabled(False)
        self._countdown_remaining = 5
        self._countdown_btn.setText(f"Preview in {self._countdown_remaining}s…")

        self._countdown_timer = QTimer(self)
        self._countdown_timer.timeout.connect(self._tick_countdown)
        self._countdown_timer.start(1000)

    @pyqtSlot()
    def _tick_countdown(self) -> None:
        self._countdown_remaining -= 1
        if self._countdown_remaining > 0:
            self._countdown_btn.setText(f"Preview in {self._countdown_remaining}s…")
        else:
            self._countdown_timer.stop()
            self._countdown_btn.setText("Preview in 5s")
            self._countdown_btn.setEnabled(True)
            self._show_ocr_preview()

    # ------------------------------------------------------------------
    # Display update
    # ------------------------------------------------------------------
    def _refresh_display(self) -> None:
        s = self._state
        bpm, obpm, dbpm = calculate_bpm(s)

        self._bpm_val.setText(_sign(bpm))
        self._bpm_val.setStyleSheet(
            f"color: {_bpm_color(bpm)}; font-size: 54px; font-weight: bold;"
        )
        self._obpm_val.setText(_sign(obpm))
        self._obpm_val.setStyleSheet(
            f"color: {_bpm_color(obpm)}; font-size: 34px; font-weight: bold;"
        )
        self._dbpm_val.setText(_sign(dbpm))
        self._dbpm_val.setStyleSheet(
            f"color: {_bpm_color(dbpm)}; font-size: 34px; font-weight: bold;"
        )

        avg_c = aggregate_bpm_stat_contributions(s)
        pos_items, neg_items = top_bpm_stat_contributors(avg_c, 3)
        self._contrib_pos_col.setText(_format_contributor_column(pos_items, 3))
        self._contrib_neg_col.setText(_format_contributor_column(neg_items, 3))

        # Row 0
        self._card_kills.set_value(str(s.kills))
        self._card_deaths.set_value(str(s.deaths))
        kd = s.kills / max(1, s.deaths)
        self._card_kd.set_value(f"{kd:.2f}")
        self._card_damage.set_value(f"{s.damage:,}")
        elapsed = s.active_seconds()
        dpm = (s.damage / elapsed) * 60
        self._card_dpm.set_value(f"{dpm:.0f}")
        self._card_healing.set_value(f"{s.healing:,}")
        self._card_assists.set_value(str(s.assists))

        # Row 1 — OCR support stats (dim label when zero to reduce noise)
        def _ocr_val(n: int) -> tuple[str, str]:
            return (str(n), "#f8f8f2") if n > 0 else ("—", "#44475a")

        for card, val in (
            (self._card_destruct, s.destruction),
            (self._card_captures, s.captures),
            (self._card_defenses, s.defenses),
            (self._card_bstabs,   s.backstabs),
            (self._card_invuns,   s.invuns),
            (self._card_teles,    s.teleports),
            (self._card_hshots,   s.headshots),
        ):
            text, colour = _ocr_val(val)
            card.set_value(text, colour)

        minutes = int(elapsed // 60)
        seconds = int(elapsed % 60)
        self._time_label.setText(f"Time: {minutes}:{seconds:02d}")

    def _push_feed(self, text: str, kind: str = "") -> None:
        colours = {
            "kill":   "#69f0ae",
            "death":  "#ff6e6e",
            "damage": "#ffd740",
            "heal":   "#40c4ff",
            "capture":"#ea80fc",
            "ocr":    "#8be9fd",
            "system": "#6272a4",
        }
        colour = colours.get(kind, "#f8f8f2")
        ts = time.strftime("%H:%M:%S")
        item = QListWidgetItem(f"[{ts}]  {text}")
        item.setForeground(QColor(colour))
        self._feed_list.addItem(item)
        self._feed_list.scrollToBottom()

        # Keep only last 5 visible rows
        while self._feed_list.count() > 5:
            self._feed_list.takeItem(0)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------
    def closeEvent(self, event) -> None:
        self._watcher.stop()
        self._tab_watcher.quit()
        self._tab_watcher.wait(2000)
        super().closeEvent(event)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="TF2 BPM Tracker")
    parser.add_argument(
        "--player", default="",
        help="Your in-game name (used to filter kill/death events from the log)"
    )
    parser.add_argument(
        "--log", default=str(DEFAULT_LOG_PATH),
        help="Path to TF2 console.log"
    )
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setApplicationName("TF2 BPM Tracker")

    window = MainWindow(
        player_name=args.player,
        log_path=Path(args.log),
    )
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
