"""
vision.py — Screen-capture and OCR module for TF2 scoreboard scraping.

Locates the TF2 window, grabs a screenshot of the scoreboard region,
and uses Tesseract OCR to extract numeric stats (kills, deaths, damage,
healing).  Gracefully degrades if dependencies are missing.

Requirements:
    pip install Pillow pygetwindow pytesseract pywin32
    + Tesseract-OCR installed at TESSERACT_CMD path.

Scoreboard region heuristics target 1920×1080.  The crop ratios are
used to scale to any resolution automatically.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# Optional dependency guards
# ---------------------------------------------------------------------------
try:
    import pygetwindow as gw
    _HAS_GW = True
except ImportError:
    _HAS_GW = False

try:
    from PIL import Image, ImageFilter, ImageOps
    import pytesseract
    _HAS_OCR = True
except ImportError:
    _HAS_OCR = False

try:
    import win32gui
    import win32ui
    import win32con
    import win32api
    _HAS_WIN32 = True
except ImportError:
    _HAS_WIN32 = False

# Path to Tesseract executable — adjust if installed elsewhere
TESSERACT_CMD = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

# ---------------------------------------------------------------------------
# Scoreboard crop ratios (relative to window size, tuned for the thin
# two-row stats strip at the BOTTOM of the screen used by many custom HUDs).
#
# Strip layout (left → right, two rows stacked):
#   [TOP ROW]    Assists | Captures | (Domination skip) | Backstabs | Teleports | Healing
#   [BOTTOM ROW] Destruc | Defenses | (Revenge    skip) | Invuns    | Headshots | Damage
#
# All values are fractions of the TF2 window dimensions (0.0–1.0).
# Use the X/Y/W/H offset controls + "Preview Crop" button in the app to
# fine-tune these for your specific resolution and HUD layout.
# ---------------------------------------------------------------------------
_ROW_TOP    = (0.964, 0.981)   # (top%, bottom%) for the upper stat row
_ROW_BOTTOM = (0.982, 0.998)   # (top%, bottom%) for the lower stat row

_SCOREBOARD = {
    # name: (left, top, right, bottom)  — fractions of window size
    # ── Pair 1 ───────────────────────────────────────────────────────────────
    "assists":     (0.115, _ROW_TOP[0],    0.245, _ROW_TOP[1]),
    "destruction": (0.115, _ROW_BOTTOM[0], 0.245, _ROW_BOTTOM[1]),
    # ── Pair 2 ───────────────────────────────────────────────────────────────
    "captures":    (0.255, _ROW_TOP[0],    0.390, _ROW_TOP[1]),
    "defenses":    (0.255, _ROW_BOTTOM[0], 0.390, _ROW_BOTTOM[1]),
    # ── Pair 3: Domination / Revenge — SKIPPED ──────────────────────────────
    # ── Pair 4 ───────────────────────────────────────────────────────────────
    "backstabs":   (0.558, _ROW_TOP[0],    0.688, _ROW_TOP[1]),
    "invuns":      (0.558, _ROW_BOTTOM[0], 0.688, _ROW_BOTTOM[1]),
    # ── Pair 5 ───────────────────────────────────────────────────────────────
    "teleports":   (0.692, _ROW_TOP[0],    0.818, _ROW_TOP[1]),
    "headshots":   (0.692, _ROW_BOTTOM[0], 0.818, _ROW_BOTTOM[1]),
    # ── Pair 6 ───────────────────────────────────────────────────────────────
    "healing":     (0.820, _ROW_TOP[0],    0.995, _ROW_TOP[1]),
    "damage":      (0.820, _ROW_BOTTOM[0], 0.995, _ROW_BOTTOM[1]),
}

# Colours for the Preview Crop overlay (RGB)
_PREVIEW_COLOURS = {
    "assists":     (255, 183,  77),   # amber
    "destruction": (255, 112,  67),   # deep orange
    "captures":    (102, 187, 106),   # green
    "defenses":    ( 38, 166, 154),   # teal
    "backstabs":   (171, 110, 255),   # purple
    "invuns":      (236,  64, 122),   # pink
    "teleports":   (  0, 188, 212),   # cyan
    "headshots":   (255, 215,   0),   # gold
    "healing":     ( 64, 196, 255),   # sky blue
    "damage":      (255,  82,  82),   # red
}

# Number of header rows to skip in OCR output
_HEADER_SKIP = 0

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class ScoreboardData:
    # Sourced from log (included for completeness but never overwrite state)
    kills:       Optional[int] = None
    deaths:      Optional[int] = None
    # OCR-sourced stats
    assists:     Optional[int] = None
    destruction: Optional[int] = None
    captures:    Optional[int] = None
    defenses:    Optional[int] = None
    backstabs:   Optional[int] = None
    invuns:      Optional[int] = None
    teleports:   Optional[int] = None
    headshots:   Optional[int] = None
    healing:     Optional[int] = None
    damage:      Optional[int] = None
    timestamp: float = field(default_factory=time.time)
    raw_text: str = ""
    success: bool = False

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()
                if isinstance(v, (int, type(None)))}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _find_tf2_window():
    """Return pygetwindow handle or None."""
    if not _HAS_GW:
        return None
    for title in gw.getAllTitles():
        if "team fortress" in title.lower():
            wins = gw.getWindowsWithTitle(title)
            if wins:
                return wins[0]
    return None


def _grab_window(win) -> Optional["Image.Image"]:
    """Grab the entire TF2 window as a single screenshot."""
    if not _HAS_OCR:
        return None
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab(bbox=(win.left, win.top,
                                   win.left + win.width, win.top + win.height))
        if img.width < 1 or img.height < 1:
            return None
        return img
    except Exception:
        return None


def _crop_region(full_img: "Image.Image", win_w: int, win_h: int,
                 crop: tuple[float, float, float, float]) -> Optional["Image.Image"]:
    """Crop a fractional region from an already-captured full window image."""
    try:
        x1 = int(crop[0] * win_w)
        y1 = int(crop[1] * win_h)
        x2 = int(crop[2] * win_w)
        y2 = int(crop[3] * win_h)
        if x2 <= x1 or y2 <= y1:
            return None
        img = full_img.crop((x1, y1, x2, y2))
        if img.width < 1 or img.height < 1:
            return None
        return img
    except Exception:
        return None


def _grab_region(win, crop: tuple[float, float, float, float]) -> Optional["Image.Image"]:
    """Screenshot a fractional region of the given window (legacy single-grab path)."""
    if not _HAS_OCR:
        return None
    try:
        left = win.left
        top = win.top
        w = win.width
        h = win.height

        x1 = int(left + crop[0] * w)
        y1 = int(top + crop[1] * h)
        x2 = int(left + crop[2] * w)
        y2 = int(top + crop[3] * h)

        if x2 <= x1 or y2 <= y1:
            return None
        from PIL import ImageGrab
        img = ImageGrab.grab(bbox=(x1, y1, x2, y2))
        if img.width < 1 or img.height < 1:
            return None
        return img
    except Exception:
        return None


def _preprocess(img: "Image.Image") -> "Image.Image":
    """Enhance image contrast for better OCR accuracy on dark UI."""
    if img.width < 1 or img.height < 1:
        return img
    img = img.convert("L")                       # greyscale
    img = ImageOps.autocontrast(img, cutoff=2)   # stretch histogram
    img = img.filter(ImageFilter.SHARPEN)
    # Scale up 4× — thin strips need more aggressive upscaling for Tesseract
    new_w = max(img.width * 4, 32)
    new_h = max(img.height * 4, 32)
    img = img.resize((new_w, new_h), Image.LANCZOS)
    return img


def _ocr_numbers(img: "Image.Image", _col_name: str = "") -> list[int]:
    """Run Tesseract in numeric mode and return all integers found."""
    if not _HAS_OCR:
        return []
    try:
        pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD
        cfg = "--psm 7 -c tessedit_char_whitelist=0123456789"
        text = pytesseract.image_to_string(img, config=cfg)
        nums = [int(x) for x in re.findall(r"\d+", text)]
        # #region agent log
        import json, time as _t
        from pathlib import Path
        _p = Path(__file__).parent / "debug-32527d.log"
        _entry = {"sessionId":"32527d","timestamp":int(_t.time()*1000),
                  "location":"vision.py:_ocr_numbers","message":"raw OCR text",
                  "data":{"col": _col_name, "raw_text": text.strip(), "parsed_nums": nums},
                  "hypothesisId":"H-B,H-D"}
        with open(_p,"a",encoding="utf-8") as _f: _f.write(json.dumps(_entry)+"\n")
        # #endregion
        return nums
    except Exception:
        return []


def _grab_full_scoreboard(win) -> Optional["Image.Image"]:
    """Grab the full scoreboard area (centre of screen) for combined OCR."""
    if not _HAS_OCR:
        return None
    try:
        from PIL import ImageGrab
        left = win.left
        top = win.top
        w = win.width
        h = win.height
        # Scoreboard spans roughly 30-85% of the window
        x1 = int(left + 0.30 * w)
        y1 = int(top  + 0.25 * h)
        x2 = int(left + 0.85 * w)
        y2 = int(top  + 0.78 * h)
        return ImageGrab.grab(bbox=(x1, y1, x2, y2))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Public scraper
# ---------------------------------------------------------------------------
class ScoreboardScraper:
    """
    Attempts to read the in-game scoreboard via OCR.

    Usage:
        scraper = ScoreboardScraper(player_row=0)   # 0 = first row (you)
        data = scraper.scrape()
        if data.success:
            print(data.kills, data.deaths)
    """

    def __init__(self, player_row: int = 0) -> None:
        """
        player_row: which row in the scoreboard belongs to the local player
                    (0-indexed after header rows).
        """
        self.player_row = player_row
        self._available = _HAS_GW and _HAS_OCR
        # Crop offsets as fractions of window size (set via set_crop_offset)
        self._dx: float = 0.0
        self._dy: float = 0.0
        self._dw: float = 0.0
        self._dh: float = 0.0

    def set_crop_offset(self, dx: float, dy: float, dw: float, dh: float) -> None:
        """
        Shift and resize the scoreboard crop region to compensate for custom HUDs.
        All values are fractions of the window dimensions.
          dx/dy — shift the whole region left/up (negative) or right/down (positive)
          dw/dh — expand (positive) or shrink (negative) the captured area
        """
        self._dx = dx
        self._dy = dy
        self._dw = dw
        self._dh = dh

    @property
    def available(self) -> bool:
        return self._available

    def scrape(self) -> ScoreboardData:
        """
        Take a scoreboard screenshot and extract numeric stats.
        Returns ScoreboardData(success=False) if anything fails.
        """
        data = ScoreboardData()

        if not self._available:
            return data

        win = _find_tf2_window()
        if win is None:
            return data

        # Grab the entire window ONCE — all crops come from this single frame so
        # no stat can be read from a different moment in time (e.g. after Tab release).
        full_img = _grab_window(win)
        if full_img is None:
            return data
        win_w, win_h = win.width, win.height

        # #region agent log
        import json as _json, time as _t2
        from pathlib import Path as _Path
        _p2 = _Path(__file__).parent / "debug-32527d.log"
        _e2 = {"sessionId":"32527d","timestamp":int(_t2.time()*1000),
               "location":"vision.py:scrape","message":"single full-window grab done",
               "data":{"win_w":win_w,"win_h":win_h,"img_w":full_img.width,"img_h":full_img.height},
               "hypothesisId":"H-E"}
        with open(_p2,"a",encoding="utf-8") as _f2: _f2.write(_json.dumps(_e2)+"\n")
        # #endregion

        # Per-column OCR — apply user-defined crop offsets to every column
        raw_parts: dict[str, list[int]] = {}
        for col, (l, t, r, b) in _SCOREBOARD.items():
            adjusted = (
                l + self._dx,
                t + self._dy,
                r + self._dx + self._dw,
                b + self._dy + self._dh,
            )
            img = _crop_region(full_img, win_w, win_h, adjusted)
            if img is None:
                raw_parts[col] = []
                continue
            proc = _preprocess(img)
            numbers = _ocr_numbers(proc, _col_name=col)
            raw_parts[col] = numbers

        # Extract the player's row value from each column
        # Each column image contains one number per scoreboard row.
        row = self.player_row + _HEADER_SKIP  # skip header rows

        def _get(col: str) -> Optional[int]:
            nums = raw_parts.get(col, [])
            if row < len(nums):
                return nums[row]
            if nums:                        # fallback: take first number
                return nums[0]
            return None

        for stat in ("assists", "destruction", "captures", "defenses",
                     "backstabs", "invuns", "teleports", "headshots",
                     "healing", "damage"):
            setattr(data, stat, _get(stat))

        data.success = any(
            getattr(data, s) is not None
            for s in ("damage", "healing", "assists", "captures")
        )
        data.raw_text = str(raw_parts)
        return data

    def capture_preview(self) -> Optional["Image.Image"]:
        """
        Grab the full TF2 window and draw coloured rectangles showing exactly
        where each stat column will be cropped for OCR, incorporating the
        current dx/dy/dw/dh offsets.

        Returns a PIL Image, or None if the TF2 window cannot be found or
        the required libraries are not installed.
        """
        if not self._available:
            return None

        win = _find_tf2_window()
        if win is None:
            return None

        try:
            from PIL import ImageGrab, ImageDraw, ImageFont
            # Full window screenshot
            full = ImageGrab.grab(
                bbox=(win.left, win.top,
                      win.left + win.width, win.top + win.height)
            )
            draw = ImageDraw.Draw(full, "RGBA")
            w, h = full.size

            for col, (l, t, r, b) in _SCOREBOARD.items():
                # Apply offsets
                x1 = int((l + self._dx) * w)
                y1 = int((t + self._dy) * h)
                x2 = int((r + self._dx + self._dw) * w)
                y2 = int((b + self._dy + self._dh) * h)

                # Clamp to window
                x1, x2 = max(0, x1), min(w, x2)
                y1, y2 = max(0, y1), min(h, y2)

                colour = _PREVIEW_COLOURS.get(col, (255, 255, 255))
                fill   = colour + (40,)    # semi-transparent fill
                border = colour + (220,)   # opaque border

                draw.rectangle([x1, y1, x2, y2], fill=fill, outline=border, width=2)

                # Label
                label = col.upper()
                draw.text((x1 + 3, y1 + 2), label, fill=border)

            return full
        except Exception:
            return None


# ---------------------------------------------------------------------------
# Quick self-test
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    scraper = ScoreboardScraper()
    if not scraper.available:
        print("OCR dependencies not available. Install Pillow, pytesseract, pygetwindow.")
    else:
        print("Scraping scoreboard…")
        result = scraper.scrape()
        print(f"Success: {result.success}")
        print(f"  Kills:   {result.kills}")
        print(f"  Deaths:  {result.deaths}")
        print(f"  Damage:  {result.damage}")
        print(f"  Healing: {result.healing}")
