# TF2 BPM Tracker

A standalone dark-mode dashboard that calculates a real-time **Box Plus-Minus (BPM)** score for Team Fortress 2, displayed on a secondary monitor.

---

## What It Shows

| Metric | Description |
|--------|-------------|
| **BPM** | Total Box Plus-Minus — composite performance vs. class average |
| **OBPM** | Offensive contribution (Damage + Kills Z-scores, weighted by class) |
| **DBPM** | Defensive contribution (Deaths + Healing Z-scores, weighted by class) |
| Live stats | Kills, Deaths, Damage, Healing, K/D ratio, DPM |
| Event feed | Scrolling log of the last 5 parsed game events |

---

## Prerequisites

### 1 — Python 3.11+

Download from [python.org](https://www.python.org/downloads/).

### 2 — Python packages

```
pip install -r requirements.txt
```

### 3 — Tesseract OCR  *(required for scoreboard scraping)*

Download the Windows installer from [UB Mannheim Tesseract](https://github.com/UB-Mannheim/tesseract/wiki) and install to:

```
C:\Program Files\Tesseract-OCR\
```

If you install elsewhere, update the `TESSERACT_CMD` constant in `vision.py`.

### 4 — Enable TF2 console logging

Add these two lines to your `autoexec.cfg`
(`…\tf\cfg\autoexec.cfg`):

```
con_logfile console.log
con_timestamp 1
```

`con_timestamp 1` prefixes each line with a time stamp; the tracker strips that prefix before matching player names so kills and deaths align with `--player`.

Restart TF2 after saving.

### 5 — (Optional) Run as Administrator for Tab-key detection

The `keyboard` library needs elevated privileges on some Windows installs to capture global hotkeys. Right-click `python.exe` → *Run as administrator* when launching the tracker, or the Tab trigger will be silently skipped (scoreboard OCR won’t run unless you fix permissions or use another input method).

---
## Usage

```
python app.py
```

Optional arguments:

```
python app.py --player "YourSteamName" --log "C:\path\to\console.log"
```

- `--player` filters kill/death events to only count your actions.
- `--log` overrides the default log path.

After launching:
1. Move the window to your secondary monitor.
2. Select your current class from the dropdown (or keep *Unknown* for generic weights).
3. Join a TF2 server — events start populating automatically.
4. Press **Tab** in-game (with the scoreboard open long enough for the scrape) to run an OCR scoreboard read.
5. Click **Reset Session** when you switch classes or join a new game.

---

## How BPM Is Calculated

```
time_factor = 600 / active_seconds          # normalise to per-10-min

Z_damage  = (damage_10min  − μ_damage)  / σ_damage
Z_kills   = (kills_10min   − μ_kills)   / σ_kills
Z_deaths  = (deaths_10min  − μ_deaths)  / σ_deaths
Z_healing = (healing_10min − μ_healing) / σ_healing

OBPM = w_damage × Z_damage + w_kills × Z_kills
DBPM = w_deaths × Z_deaths + w_healing × Z_healing
BPM  = OBPM + DBPM
```

Class-specific μ, σ, and weights live in `app.py` under `CLASS_BASELINES` and `CLASS_WEIGHTS`.  Replace the placeholder values with empirical data from logs or community statistics for higher accuracy.

---

## File Structure

```
tf2bpm/
├── app.py          ← Main GUI, BPM engine, wiring
├── monitor.py      ← Watchdog log tailer + regex parser
├── vision.py       ← PyGetWindow + Tesseract OCR scoreboard scraper
├── requirements.txt
├── .gitignore      ← Ignores __pycache__ and debug-*.log
└── README.md
```

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| "Log not found" in status bar | Check TF2 `autoexec.cfg` has `con_logfile console.log`; verify the path |
| OCR shows "unavailable" | Install `pytesseract`, `pygetwindow`, `Pillow`; check Tesseract path |
| Tab trigger does nothing | Run as Administrator; `keyboard` package needs elevated rights |
| BPM jumps wildly early in a match | Normal — time-normalisation amplifies stats when `active_seconds` is small; smooths out after ~2 min |
| Wrong player stats parsed | Pass `--player "YourExactName"` on launch or type it in the Player name box |
| Kills stay at zero but deaths increment | Confirm `--player` matches the Steam display name shown in console kill lines |
