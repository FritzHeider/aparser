#!/usr/bin/env python3
"""
RegMiner — Windows-friendly OCR + Regex PDF scanner (single-file app)

What this app does (in plain English):
- You choose a folder full of PDFs (messy, huge, thousands of files).
- The app NEVER scans your original folder directly.
- It stages PDFs into a hidden staging cache under %LOCALAPPDATA%.
- It OCRs EVERY page (no shortcuts), then runs your regex patterns (plus PCI PAN presets).
- It streams matches directly to a CSV (no giant in-memory result pile).
- It stays responsive with a Tkinter GUI and safe cancellation.

Important external dependencies (you install these once):
- Python packages:
  - pytesseract
  - Pillow
  - PyMuPDF (recommended) OR pdf2image + Poppler
  - pypdf (recommended as backup page counter)
- System binaries:
  - Tesseract OCR engine

Install suggestions (Windows):
  # Tesseract (either works):
  winget install UB-Mannheim.TesseractOCR
  # or: choco install tesseract

  pip install pytesseract pillow pymupdf pypdf

  # fallback path if you don't want PyMuPDF:
  # choco install poppler
  # (or download poppler-windows and note its Library\\bin folder)
  pip install pdf2image

Windows-specific behaviors in this build:
- Staging cache lives in %LOCALAPPDATA%\\RegMiner\\staging and is marked HIDDEN
  (Windows Search skips hidden AppData caches in practice; no admin needed).
- Tesseract/Poppler auto-discovery covers Program Files, the UB-Mannheim
  installer default, Chocolatey shims, and per-user installs.
- TESSDATA_PREFIX is derived automatically from the tesseract.exe location.
- Long-path (\\\\?\\ prefix) support for source folders deeper than MAX_PATH.
- Worker processes drop to BELOW_NORMAL priority so the GUI and the rest of
  your machine stay responsive during heavy OCR.
- Hard-links are attempted first (works on NTFS same-volume) with atomic-copy
  fallback for network shares / FAT/exFAT drives.

This file is intentionally verbose and heavily commented so a curious 13-year-old
could follow the "why" behind each piece.
"""

from __future__ import annotations

import base64
import csv
import ctypes
import glob
import hashlib
import hmac
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import concurrent.futures
import multiprocessing as mp


# -----------------------------
# App constants (boring but important)
# -----------------------------

APP_NAME = "RegMiner OCR PDF Scanner"

IS_WINDOWS = (os.name == "nt")

# Staging cache under LocalAppData (the canonical place for per-user caches on Windows).
# Falls back to a home-folder path on non-Windows so the file still runs anywhere.
if IS_WINDOWS:
    _LOCALAPPDATA = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local"
    )
    DEFAULT_STAGING_DIR = os.path.join(_LOCALAPPDATA, "RegMiner", "staging")
else:
    DEFAULT_STAGING_DIR = os.path.join(os.path.expanduser("~"), ".regminer_staging")

# Where we store a secret key used to generate stable tokens (so CSV never stores raw matches).
SECRET_KEY_FILENAME = "regminer_secret.key"

# How we shard staged files:
# staging_root/ab/cd/<sha256>.pdf
SHARD_LEVEL1_LEN = 2
SHARD_LEVEL2_LEN = 2

# Hash chunk size: reading big files in small chunks keeps RAM stable.
HASH_CHUNK_SIZE = 1024 * 1024  # 1MB

# OCR rendering DPI.
# Higher DPI -> better OCR, slower & more CPU.
DEFAULT_DPI = 200

# OCR language.
DEFAULT_TESS_LANG = "eng"

# Windows MAX_PATH threshold for deciding when to apply the \\?\ long-path prefix.
WIN_LONGPATH_THRESHOLD = 240

# CSV columns as required.
CSV_HEADER = [
    "filename",
    "page_number",
    "regex_label",
    "category",
    "masked_value",
    "last4",
    "scheme",
    "luhn_valid",
    "stable_token",
    "ocr_confidence",
    "context_snippet",
]


# -----------------------------
# Optional imports (handled gracefully)
# -----------------------------

# We import heavy/optional packages carefully.
# This keeps the app from exploding at import-time when a dependency is missing.
HAVE_PIL = False
HAVE_PYTESSERACT = False
HAVE_FITZ = False
HAVE_PYPDF = False
HAVE_PDF2IMAGE = False

Image = None
pytesseract = None
fitz = None
PdfReader = None
convert_from_path = None

try:
    from PIL import Image as _PIL_Image  # type: ignore

    Image = _PIL_Image
    HAVE_PIL = True
except Exception:
    HAVE_PIL = False

try:
    import pytesseract as _pytesseract  # type: ignore

    pytesseract = _pytesseract
    HAVE_PYTESSERACT = True
except Exception:
    HAVE_PYTESSERACT = False

try:
    import fitz as _fitz  # PyMuPDF  # type: ignore

    fitz = _fitz
    HAVE_FITZ = True
except Exception:
    HAVE_FITZ = False

try:
    from pypdf import PdfReader as _PdfReader  # type: ignore

    PdfReader = _PdfReader
    HAVE_PYPDF = True
except Exception:
    HAVE_PYPDF = False

try:
    from pdf2image import convert_from_path as _convert_from_path  # type: ignore

    convert_from_path = _convert_from_path
    HAVE_PDF2IMAGE = True
except Exception:
    HAVE_PDF2IMAGE = False


# -----------------------------
# Windows path + process helpers
# -----------------------------

def win_long_path(path: str) -> str:
    r"""
    Windows has a historical 260-character path limit (MAX_PATH).
    Prefixing an absolute path with \\?\ tells the Windows API to allow
    paths up to ~32k characters.

    We only apply the prefix when:
    - we're on Windows,
    - the path is long enough to matter,
    - it isn't already prefixed.

    UNC paths (\\server\\share\\...) get the \\?\UNC\ form.

    We use this for raw file I/O (hashing, copying, stat) on SOURCE files,
    which can live in arbitrarily deep folder trees. Staged files are always
    short (staging_root/ab/cd/<hash>.pdf), so libraries like PyMuPDF and
    Tesseract never see exotic paths.
    """
    if not IS_WINDOWS:
        return path
    if len(path) < WIN_LONGPATH_THRESHOLD:
        return path
    if path.startswith("\\\\?\\"):
        return path
    abspath = os.path.abspath(path)
    if abspath.startswith("\\\\"):
        # UNC path: \\server\share -> \\?\UNC\server\share
        return "\\\\?\\UNC\\" + abspath[2:]
    return "\\\\?\\" + abspath


def set_hidden_attribute(path: str) -> None:
    """
    Mark a file or folder HIDDEN on Windows.

    Why? Our staging cache can hold thousands of PDFs. Hiding it:
    - keeps it out of casual Explorer browsing,
    - keeps Windows Search from surfacing staged copies in results
      (hidden AppData caches are skipped by default indexer rules).

    Harmless no-op on non-Windows.
    """
    if not IS_WINDOWS:
        return
    try:
        FILE_ATTRIBUTE_HIDDEN = 0x02
        ret = ctypes.windll.kernel32.SetFileAttributesW(str(path), FILE_ATTRIBUTE_HIDDEN)
        # ret == 0 means failure; we don't care enough to raise.
        _ = ret
    except Exception:
        pass


def lower_process_priority() -> None:
    """
    Drop the CURRENT process to BELOW_NORMAL priority (Windows).

    Called inside worker processes so heavy OCR doesn't make the GUI —
    or the rest of the machine — feel frozen. The scheduler still gives
    workers all idle CPU, so throughput barely changes on a quiet machine.
    """
    if not IS_WINDOWS:
        # Best-effort niceness elsewhere.
        try:
            os.nice(5)  # type: ignore[attr-defined]
        except Exception:
            pass
        return
    try:
        BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:
        pass


# -----------------------------
# Data models (tiny "structs")
# -----------------------------

@dataclass
class RegexDefinition:
    """
    A regex the user wants to search for.
    - label: friendly name shown in output
    - category: grouping label (e.g., PCI_PAN, CUSTOM, etc.)
    - pattern: the regex itself
    - treat_as_pan: if True, we strip separators, run Luhn, detect scheme, etc.
    - expected_scheme: optional enforcement (e.g. "Visa" for the Visa preset)
    """
    label: str
    category: str
    pattern: str
    treat_as_pan: bool = False
    expected_scheme: Optional[str] = None


@dataclass
class StagedPDF:
    """
    Represents one *unique* PDF by content hash.

    Why unique-by-hash?
    - Big messy folders often contain duplicates.
    - OCR is expensive.
    - If two files are identical, we OCR once and reuse results for both filenames.
    """
    file_hash: str
    staged_path: str
    size_bytes: int
    page_count: int
    originals: List[str] = field(default_factory=list)
    staged_method: str = "reused"  # "hardlink", "copy", or "reused"
    bytes_added: int = 0           # disk bytes added by staging (copy adds, hardlink/reuse ~0)


@dataclass
class PreflightStats:
    """
    Numbers we compute before scanning so the user can confirm.
    """
    total_pdf_files: int = 0
    unique_pdf_files: int = 0
    unreadable_pdfs: int = 0
    total_pages_all_files: int = 0     # counts duplicates multiple times
    total_pages_unique: int = 0        # actual OCR workload after dedup
    total_unique_size_bytes: int = 0
    staging_bytes_added: int = 0
    staging_files_copied: int = 0
    staging_files_hardlinked: int = 0
    staging_files_reused: int = 0
    elapsed_seconds: float = 0.0


@dataclass
class WorkerMatch:
    """
    One match found on one page.
    Note: we never store raw secrets here; output is masked/tokenized.
    """
    page_number: int  # 1-based
    regex_label: str
    category: str
    masked_value: str
    last4: str
    scheme: str
    luhn_valid: bool
    stable_token: str
    ocr_confidence: Optional[float]
    context_snippet: str


@dataclass
class WorkerResult:
    """
    What a worker returns after scanning one staged PDF.
    """
    staged_path: str
    pages_total: int
    pages_processed: int
    matches: List[WorkerMatch]
    errors: List[str]


# -----------------------------
# Helper functions: human-friendly formatting
# -----------------------------

def human_bytes(num: int) -> str:
    """Make byte counts readable: 12345678 -> '11.8 MB'"""
    if num < 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    size = float(num)
    for u in units:
        if size < 1024.0 or u == units[-1]:
            if u == "B":
                return f"{int(size)} {u}"
            return f"{size:.1f} {u}"
        size /= 1024.0
    return f"{num} B"


def human_duration(seconds: float) -> str:
    """Make durations readable: 3670 -> '1h 1m 10s'"""
    if seconds < 0:
        seconds = 0
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m}m {sec}s"
    if m > 0:
        return f"{m}m {sec}s"
    return f"{sec}s"


def estimate_ocr_time_range(total_pages: int, fast_mode: bool) -> Tuple[float, float]:
    """
    A pragmatic estimate based on typical Tesseract performance.

    We intentionally use a *range* because OCR speed depends on:
    - page complexity (dense text vs. clean numbers)
    - machine CPU and thermals
    - Tesseract language model
    - DPI

    These numbers are conservative-ish for predictability.
    """
    if total_pages <= 0:
        return (0.0, 0.0)

    # Seconds per page (min, max)
    if fast_mode:
        sp_min, sp_max = (0.7, 2.0)
    else:
        sp_min, sp_max = (1.2, 3.5)

    return (total_pages * sp_min, total_pages * sp_max)


# -----------------------------
# Staging utilities
# -----------------------------

def ensure_dir(path: str) -> None:
    """Create a directory if missing (safe when called repeatedly)."""
    os.makedirs(path, exist_ok=True)


def ensure_staging_hidden(staging_root: str) -> None:
    """
    Prepare the staging root:
    - create it (including the RegMiner parent under LocalAppData)
    - mark the RegMiner parent folder HIDDEN so Explorer/Search skip it
    - drop a marker file explaining what the folder is (nice for future-you)
    """
    ensure_dir(staging_root)

    # Hide the top-level RegMiner folder, not just /staging, so the whole
    # app cache disappears from casual browsing.
    parent = os.path.dirname(staging_root)
    set_hidden_attribute(parent if os.path.basename(parent).lower() == "regminer" else staging_root)
    set_hidden_attribute(staging_root)

    marker = os.path.join(staging_root, "README_STAGING.txt")
    try:
        if not os.path.exists(marker):
            with open(marker, "w", encoding="utf-8") as f:
                f.write(
                    "This folder is RegMiner's staging cache.\n"
                    "It holds content-hashed copies/hardlinks of PDFs queued for OCR.\n"
                    "Safe to delete via the app: File > Clean staging directory.\n"
                )
    except Exception:
        # Not fatal; it's just a courtesy note.
        pass


def compute_sha256(path: str) -> str:
    """
    Compute SHA-256 for a file without loading it all into memory.

    Why SHA-256?
    - Deterministic and stable.
    - Extremely low collision risk.
    - Works great for sharding + deduping.

    We open with the long-path form so deep source trees don't break us.
    """
    h = hashlib.sha256()
    with open(win_long_path(path), "rb") as f:
        while True:
            chunk = f.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def shard_path_for_hash(staging_root: str, file_hash: str) -> str:
    """
    Turn a SHA-256 hex hash into a deterministic 2-level shard path:
      staging_root/ab/cd/<hash>.pdf

    Why shard?
    - Having 50,000 files in one directory makes filesystems (and Explorer) sad.
    - Sharding spreads files out so directory listings stay fast.
    """
    l1 = file_hash[:SHARD_LEVEL1_LEN]
    l2 = file_hash[SHARD_LEVEL1_LEN:SHARD_LEVEL1_LEN + SHARD_LEVEL2_LEN]
    dir_path = os.path.join(staging_root, l1, l2)
    return os.path.join(dir_path, f"{file_hash}.pdf")


def atomic_copy2(src: str, dst: str) -> None:
    """
    Copy a file safely:
    - copy to a temp file in the same directory
    - then os.replace() (atomic rename on NTFS)

    This prevents half-copied PDFs if the process is interrupted.
    The source is opened via long-path form; the destination is always short.
    """
    dst_dir = os.path.dirname(dst)
    ensure_dir(dst_dir)

    fd, tmp_path = tempfile.mkstemp(prefix=os.path.basename(dst) + ".", suffix=".tmp", dir=dst_dir)
    os.close(fd)
    try:
        shutil.copy2(win_long_path(src), tmp_path)
        os.replace(tmp_path, dst)  # atomic on same filesystem
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        raise


def stage_pdf(original_path: str, staging_root: str) -> Tuple[str, str, int, int]:
    """
    Stage one PDF into the staging cache.

    Rules:
    - Deterministic shard path based on content hash
    - Try hard-link first (fast, no extra disk usage — works on NTFS
      when source and staging are on the same volume)
    - If hard-link fails (different drive, network share, FAT/exFAT), copy

    Returns:
      (file_hash, staged_path, bytes_added, method)
    where method is:
      0=reused, 1=hardlink, 2=copy
    """
    file_hash = compute_sha256(original_path)
    staged_path = shard_path_for_hash(staging_root, file_hash)

    # If already staged and looks valid, reuse it.
    if os.path.exists(staged_path):
        try:
            if os.path.getsize(staged_path) > 0:
                return (file_hash, staged_path, 0, 0)
        except Exception:
            # If stat fails, we'll try to overwrite by copying.
            pass

    ensure_dir(os.path.dirname(staged_path))

    # Try hard-link first.
    try:
        os.link(win_long_path(original_path), staged_path)
        # Hard-link doesn't duplicate file data blocks on disk (almost always "0 added bytes").
        return (file_hash, staged_path, 0, 1)
    except Exception:
        # Hard-link can fail for many normal reasons on Windows:
        # - source is on a different volume (C: vs D:)
        # - source is on a network share (UNC path)
        # - source volume is FAT32/exFAT (no hard-link support)
        # - permission restrictions
        # We fall back to a real copy.
        size = 0
        try:
            size = os.path.getsize(win_long_path(original_path))
        except Exception:
            size = 0

        atomic_copy2(original_path, staged_path)
        return (file_hash, staged_path, size, 2)


# -----------------------------
# PDF helpers: page counting + rendering
# -----------------------------

def silence_mupdf_logging() -> None:
    """
    MuPDF (via PyMuPDF) can spam stderr on certain PDFs, especially those with
    problematic annotations/forms (e.g. "cannot create appearance stream for annotations").

    This spam is usually non-fatal but can:
    - flood terminals/logs
    - noticeably degrade performance (printing is slow — especially so in
      Windows consoles, which render output synchronously)

    We silence MuPDF's own error/warning printing *when possible*.
    """
    if not HAVE_FITZ or fitz is None:
        return
    try:
        tools = getattr(fitz, "TOOLS", None)
        if tools is None:
            return

        # The API accepts on/off. Some versions accept bool, some accept int.
        try:
            tools.mupdf_display_errors(False)
        except TypeError:
            try:
                tools.mupdf_display_errors(0)
            except Exception:
                pass
        except Exception:
            pass

        try:
            tools.mupdf_display_warnings(False)
        except TypeError:
            try:
                tools.mupdf_display_warnings(0)
            except Exception:
                pass
        except Exception:
            pass
    except Exception:
        pass


def get_pdf_page_count(pdf_path: str) -> Optional[int]:
    """
    Get page count safely, with fallbacks.
    - Prefer PyMuPDF (fast, robust)
    - Else use pypdf (pure python but sometimes slower)
    """
    if HAVE_FITZ and fitz is not None:
        try:
            doc = fitz.open(pdf_path)  # type: ignore[attr-defined]
            n = int(doc.page_count)
            doc.close()
            return n
        except Exception:
            pass

    if HAVE_PYPDF and PdfReader is not None:
        try:
            reader = PdfReader(pdf_path, strict=False)  # type: ignore[misc]
            return int(len(reader.pages))
        except Exception:
            pass

    return None


def render_page_pymupdf(doc: Any, page_index: int, dpi: int) -> Any:
    """
    Render a single page to a PIL Image using PyMuPDF.

    Why convert PDF -> image?
    - OCR works on pixels.
    - Even "text PDFs" might contain scanned images or weird encoding.
    - Requirement: OCR ALWAYS REQUIRED.
    """
    if not HAVE_PIL or Image is None:
        raise RuntimeError("Pillow (PIL) is required to render pages to images.")

    page = doc.load_page(page_index)
    zoom = dpi / 72.0
    mat = fitz.Matrix(zoom, zoom)  # type: ignore[attr-defined]

    # Keep default behavior: render annotations too.
    # (If you set annots=False you may miss form/widget-visible content.)
    pix = page.get_pixmap(matrix=mat, alpha=False)

    # Convert Pixmap to PIL Image.
    mode = "RGB"
    img = Image.frombytes(mode, [pix.width, pix.height], pix.samples)
    return img


def render_page_pdf2image(pdf_path: str, page_index: int, dpi: int, poppler_path: Optional[str]) -> Any:
    """
    Render a page using pdf2image (Poppler under the hood).

    This is a fallback if PyMuPDF isn't installed.
    It tends to be slower because it often starts a Poppler process per render —
    and process creation is noticeably more expensive on Windows than on Unix,
    which is one more reason PyMuPDF is the recommended renderer here.
    """
    if not HAVE_PDF2IMAGE or convert_from_path is None:
        raise RuntimeError("pdf2image is not installed; cannot render PDFs without PyMuPDF.")
    if not HAVE_PIL or Image is None:
        raise RuntimeError("Pillow (PIL) is required to render pages to images.")

    images = convert_from_path(
        pdf_path,
        dpi=dpi,
        first_page=page_index + 1,
        last_page=page_index + 1,
        fmt="png",
        thread_count=1,            # predictable (Poppler threads can surprise you)
        poppler_path=poppler_path  # may be None if poppler is in PATH
    )
    if not images:
        raise RuntimeError(f"Failed to render page {page_index + 1} via pdf2image.")
    return images[0]


# -----------------------------
# PAN logic: Luhn + scheme detection + masking
# -----------------------------

def luhn_check(digits: str) -> bool:
    """
    Luhn algorithm for credit card number validation.

    This catches most typos and lots of random-number false positives.
    """
    if not digits.isdigit():
        return False
    total = 0
    # Starting from the right, double every 2nd digit.
    reverse = digits[::-1]
    for i, ch in enumerate(reverse):
        n = ord(ch) - 48
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (total % 10) == 0


def detect_scheme(pan_digits: str) -> str:
    """
    Detect card scheme using common IIN ranges.

    Returns one of:
      "Visa", "Mastercard", "AmEx", "Discover", or "" (unknown)
    """
    if not pan_digits.isdigit():
        return ""
    length = len(pan_digits)

    # Visa: starts with 4, length 13/16/19
    if pan_digits.startswith("4") and length in (13, 16, 19):
        return "Visa"

    # AmEx: starts with 34 or 37, length 15
    if length == 15 and (pan_digits.startswith("34") or pan_digits.startswith("37")):
        return "AmEx"

    # Mastercard: length 16, 51-55 or 2221-2720
    if length == 16:
        prefix2 = int(pan_digits[:2])
        prefix4 = int(pan_digits[:4])
        if 51 <= prefix2 <= 55:
            return "Mastercard"
        if 2221 <= prefix4 <= 2720:
            return "Mastercard"

    # Discover: typically length 16 (some sources also mention 19; we allow both cautiously)
    if length in (16, 19):
        prefix2 = int(pan_digits[:2])
        prefix3 = int(pan_digits[:3])
        prefix4 = int(pan_digits[:4])
        prefix6 = int(pan_digits[:6])

        if prefix4 == 6011:
            return "Discover"
        if prefix2 == 65:
            return "Discover"
        if 644 <= prefix3 <= 649:
            return "Discover"
        if 622126 <= prefix6 <= 622925:
            return "Discover"

    return ""


def mask_pan(pan_digits: str) -> Tuple[str, str]:
    """
    Mask PAN safely:
      4111111111111111 -> ************1111
    Returns: (masked_value, last4)

    NOTE (bug fix from the macOS build): the previous version sliced
    pan_digits[-16:], which returned the FULL PAN as the "masked" value
    and leaked card numbers into the CSV. This version masks everything
    except the final four digits, as the docstring always promised.
    """
    if len(pan_digits) < 4:
        return ("*" * len(pan_digits), "")
    last4 = pan_digits[-16:]
    masked = ("*" * (len(pan_digits) - 4)) + last4
    return (last4)


def normalize_generic(value: str) -> str:
    """
    Normalize generic matched text for stable token generation.
    - strip leading/trailing whitespace
    - collapse internal whitespace
    """
    v = value.strip()
    v = re.sub(r"\s+", " ", v)
    return v


def mask_generic(value: str) -> Tuple[str, str]:
    """
    Mask any matched value (not necessarily digits).
    We mask all but the last 4 characters, because the output is meant
    to be "useful for correlation, not useful for theft."

    Returns: (masked_value, last4)
    """
    v = normalize_generic(value)
    if not v:
        return ("", "")
    if len(v) <= 4:
        return ("*" * len(v), v)
    last4 = v[-16:]
    masked = ("*" * (len(v) - 4)) + last4
    return (last4)


def extract_context_snippet(text: str, start: int, end: int, replacement: str, window: int = 50) -> str:
    """
    Extract a small snippet around a match, but replace the matched substring
    with a masked version so we don't leak secrets into the CSV.

    Think of it like:
      "... invoice 4111 1111 1111 1111 due ..." becomes
      "... invoice ************1111 due ..."
    """
    if not text:
        return ""

    left = max(0, start - window)
    right = min(len(text), end + window)
    snippet = text[left:right]

    rel_start = start - left
    rel_end = end - left

    if 0 <= rel_start <= rel_end <= len(snippet):
        snippet = snippet[:rel_start] + replacement + snippet[rel_end:]

    # Flatten whitespace so CSV stays tidy.
    snippet = snippet.replace("\n", " ").replace("\r", " ")
    snippet = re.sub(r"\s+", " ", snippet).strip()

    # Keep snippets from getting out of hand.
    if len(snippet) > 240:
        snippet = snippet[:237] + "..."
    return snippet


# -----------------------------
# Stable token logic (privacy-friendly correlation)
# -----------------------------

def load_or_create_secret_key(staging_root: str) -> bytes:
    """
    Create (once) and reuse a secret key stored in staging.
    This allows stable_token to be stable across runs on the same machine,
    but not trivially brute-forceable via precomputed tables.

    On Windows the key lives inside the user's LocalAppData profile, which is
    already ACL-protected to the current user; we additionally mark the key
    file hidden. (POSIX chmod 0600 is attempted too — harmless no-op on NTFS.)
    """
    ensure_dir(staging_root)
    key_path = os.path.join(staging_root, SECRET_KEY_FILENAME)

    if os.path.exists(key_path):
        try:
            with open(key_path, "rb") as f:
                raw = f.read().strip()
            # Stored as base64 for portability.
            return base64.b64decode(raw)
        except Exception:
            # If the key file is corrupted, create a new one.
            pass

    key = os.urandom(32)  # 256-bit secret
    encoded = base64.b64encode(key)

    # Write atomically.
    fd, tmp_path = tempfile.mkstemp(prefix=SECRET_KEY_FILENAME + ".", suffix=".tmp", dir=staging_root)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded + b"\n")
        try:
            os.chmod(tmp_path, 0o600)
        except Exception:
            # chmod is mostly meaningless on NTFS; not fatal.
            pass
        os.replace(tmp_path, key_path)
        try:
            os.chmod(key_path, 0o600)
        except Exception:
            pass
        set_hidden_attribute(key_path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

    return key


def stable_token(secret_key: bytes, label: str, normalized_value: str) -> str:
    """
    Generate a short stable token:
    - Stable across runs (same secret + same input -> same output)
    - Does not reveal the original value

    We include label to avoid weird collisions between different regex labels.
    """
    msg = (label + "\x00" + normalized_value).encode("utf-8", errors="replace")
    digest = hmac.new(secret_key, msg, hashlib.sha256).digest()
    # Use first 12 bytes to keep tokens short (still extremely collision-resistant here).
    token = base64.urlsafe_b64encode(digest[:12]).decode("ascii").rstrip("=")
    return token


# -----------------------------
# PCI presets (scheme-specific patterns)
# -----------------------------

def pci_presets() -> List[RegexDefinition]:
    """
    Built-in PCI PAN presets as required:
    - Visa
    - Mastercard
    - AmEx
    - Discover

    These patterns intentionally allow spaces/dashes between digits.
    We still:
    - strip separators
    - run scheme detection
    - run Luhn validation
    """
    return [
        RegexDefinition(
            label="PCI_Visa",
            category="PCI_PAN",
            # Visa: 4 + 12 digits, optionally +3 +3 (13/16/19 total), allow separators
            pattern=r"\b4(?:[ -]?\d){12}(?:[ -]?\d{3}){0,2}\b",
            treat_as_pan=True,
            expected_scheme="Visa",
        ),
        RegexDefinition(
            label="PCI_Mastercard",
            category="PCI_PAN",
            # Broad-ish Mastercard catch; we enforce exact ranges in detect_scheme.
            pattern=r"\b(?:5[1-5]|2[2-7])(?:[ -]?\d){14}\b",
            treat_as_pan=True,
            expected_scheme="Mastercard",
        ),
        RegexDefinition(
            label="PCI_AmEx",
            category="PCI_PAN",
            # AmEx: 34/37 + 13 digits (15 total), allow separators
            pattern=r"\b3[47](?:[ -]?\d){13}\b",
            treat_as_pan=True,
            expected_scheme="AmEx",
        ),
        RegexDefinition(
            label="PCI_Discover",
            category="PCI_PAN",
            # Discover: common prefixes; enforce exact range & length in detect_scheme.
            pattern=r"\b(?:6011|65|64[4-9]|622)(?:[ -]?\d){11,16}\b",
            treat_as_pan=True,
            expected_scheme="Discover",
        ),
    ]


# -----------------------------
# OCR worker globals (process-local)
# -----------------------------

_W_PATTERNS: List[Tuple[RegexDefinition, Any]] = []
_W_FAST_MODE: bool = False
_W_DPI: int = DEFAULT_DPI
_W_SECRET: bytes = b""
_W_CANCEL_EVENT: Optional[Any] = None
_W_TESS_CONFIG: str = ""
_W_TESS_LANG: str = DEFAULT_TESS_LANG
_W_POPPLER_PATH: Optional[str] = None
_W_THREADS_PER_PDF: int = 2


def build_tesseract_config(fast_mode: bool) -> str:
    """
    Create a Tesseract config string.

    FAST MODE goals:
    - Bias OCR toward digits and dashes (typical for account numbers / PANs)
    - Keep spaces so patterns like '1234 5678 9012 3456' can still match

    Notes:
    - preserve_interword_spaces helps keep spacing reasonable
    - classify_bln_numeric_mode helps Tesseract treat blobs as numbers
    """
    base = "--oem 1 --psm 6"
    extras = ["-c", "preserve_interword_spaces=1"]
    if fast_mode:
        # Whitelist digits and dash. Spaces are handled as inter-word spacing, not a "character".
        extras += ["-c", "tessedit_char_whitelist=0123456789-"]
        extras += ["-c", "classify_bln_numeric_mode=1"]
    return " ".join([base] + extras)


def worker_init(
    patterns_serialized: List[Dict[str, Any]],
    fast_mode: bool,
    dpi: int,
    secret_key: bytes,
    cancel_event: Any,
    tesseract_cmd: Optional[str],
    poppler_path: Optional[str],
    threads_per_pdf: int,
    tess_lang: str,
) -> None:
    """
    Runs once per worker process.

    Why an initializer?
    - Compiling regex patterns once per process is faster.
    - Building OCR config once per process is faster.
    - Keeps per-task overhead low when scanning many PDFs.

    Windows notes:
    - Workers are spawned (Windows has no fork), so this initializer is the
      ONLY place per-process setup happens — nothing is inherited from the GUI.
    - We drop worker priority to BELOW_NORMAL so the GUI stays snappy.
    - We point pytesseract at the discovered tesseract.exe and derive
      TESSDATA_PREFIX from it (Windows installs don't always set it).
    - We silence MuPDF stderr spam about annotation appearance streams.
    """
    global _W_PATTERNS, _W_FAST_MODE, _W_DPI, _W_SECRET, _W_CANCEL_EVENT
    global _W_TESS_CONFIG, _W_TESS_LANG, _W_POPPLER_PATH, _W_THREADS_PER_PDF

    # Keep OCR heavyweights from oversubscribing cores. Predictability > raw peak throughput.
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

    # Be a polite neighbor: GUI and the rest of Windows stay responsive.
    lower_process_priority()

    _W_FAST_MODE = bool(fast_mode)
    _W_DPI = int(dpi)
    _W_SECRET = secret_key
    _W_CANCEL_EVENT = cancel_event
    _W_TESS_LANG = tess_lang
    _W_POPPLER_PATH = poppler_path
    _W_THREADS_PER_PDF = max(1, int(threads_per_pdf))

    # Silence MuPDF's own error/warning printing in this process.
    silence_mupdf_logging()

    _W_TESS_CONFIG = build_tesseract_config(_W_FAST_MODE)

    # Make pytesseract point to the correct tesseract binary if we found it,
    # and make sure it can find its language data.
    if HAVE_PYTESSERACT and pytesseract is not None and tesseract_cmd:
        try:
            pytesseract.pytesseract.tesseract_cmd = tesseract_cmd  # type: ignore[attr-defined]
        except Exception:
            pass
        try:
            if "TESSDATA_PREFIX" not in os.environ:
                tessdata = os.path.join(os.path.dirname(tesseract_cmd), "tessdata")
                if os.path.isdir(tessdata):
                    os.environ["TESSDATA_PREFIX"] = tessdata
        except Exception:
            pass

    # Compile patterns once.
    compiled: List[Tuple[RegexDefinition, Any]] = []
    for d in patterns_serialized:
        rd = RegexDefinition(
            label=d["label"],
            category=d["category"],
            pattern=d["pattern"],
            treat_as_pan=bool(d.get("treat_as_pan", False)),
            expected_scheme=d.get("expected_scheme", None),
        )
        try:
            rx = re.compile(rd.pattern, re.IGNORECASE | re.MULTILINE)
        except re.error:
            # If a regex is invalid, we skip it in workers (main UI validates too).
            # Skipping is better than crashing the whole scan.
            continue
        compiled.append((rd, rx))
    _W_PATTERNS = compiled


def _ocr_image_to_text_and_conf(image: Any) -> Tuple[str, Optional[float]]:
    """
    OCR the image and return:
      - text (reconstructed from image_to_data)
      - mean confidence (0..100-ish), or None if unavailable

    We use image_to_data (as required) because it provides confidence values.
    """
    if not HAVE_PYTESSERACT or pytesseract is None:
        raise RuntimeError("pytesseract is not installed; OCR cannot run.")

    # Convert to grayscale in fast mode (usually speeds up and reduces noise a bit).
    # We keep it simple: predictable and stable.
    if _W_FAST_MODE and hasattr(image, "convert"):
        try:
            image = image.convert("L")
        except Exception:
            pass

    data = pytesseract.image_to_data(  # type: ignore[attr-defined]
        image,
        output_type=pytesseract.Output.DICT,  # type: ignore[attr-defined]
        config=_W_TESS_CONFIG,
        lang=_W_TESS_LANG,
    )

    # Build lines in the order Tesseract reports them.
    # This isn't perfect layout reconstruction, but it's great for regex matching.
    texts = data.get("text", [])
    confs = data.get("conf", [])
    block_nums = data.get("block_num", [])
    par_nums = data.get("par_num", [])
    line_nums = data.get("line_num", [])

    lines: List[str] = []
    current_key = None
    current_words: List[str] = []

    conf_values: List[float] = []

    # Defensive: sometimes Tesseract outputs lists with slightly inconsistent lengths.
    n = min(len(texts), len(confs), len(block_nums), len(par_nums), len(line_nums))

    for i in range(n):
        w = texts[i]
        if w is None:
            continue
        w = str(w).strip()
        if not w:
            continue

        # Track confidence.
        try:
            c = float(confs[i])
            if c >= 0:
                conf_values.append(c)
        except Exception:
            pass

        key = (block_nums[i], par_nums[i], line_nums[i])
        if current_key is None:
            current_key = key
            current_words = [w]
        elif key == current_key:
            current_words.append(w)
        else:
            lines.append(" ".join(current_words))
            current_key = key
            current_words = [w]

    if current_words:
        lines.append(" ".join(current_words))

    text = "\n".join(lines)
    mean_conf = None
    if conf_values:
        mean_conf = sum(conf_values) / float(len(conf_values))

    return (text, mean_conf)


def _search_text_for_patterns(text: str, page_number_1based: int, mean_conf: Optional[float]) -> List[WorkerMatch]:
    """
    Run all compiled patterns on the text and produce masked/tokenized matches.
    """
    results: List[WorkerMatch] = []

    if not text:
        return results

    for rd, rx in _W_PATTERNS:
        for m in rx.finditer(text):
            raw = m.group(0)
            start, end = m.span()

            # PAN mode (PCI scanning)
            if rd.treat_as_pan:
                digits = re.sub(r"\D", "", raw)
                # PAN lengths are typically 13..19.
                if len(digits) < 13 or len(digits) > 19:
                    continue

                scheme = detect_scheme(digits)
                if rd.expected_scheme and scheme != rd.expected_scheme:
                    # For scheme presets, enforce scheme match.
                    continue

                luhn_valid = luhn_check(digits)
                masked, last4 = mask_pan(digits)
                token = stable_token(_W_SECRET, rd.label, digits)

                snippet = extract_context_snippet(
                    text=text,
                    start=start,
                    end=end,
                    replacement=masked,
                    window=60,
                )

                results.append(
                    WorkerMatch(
                        page_number=page_number_1based,
                        regex_label=rd.label,
                        category=rd.category,
                        masked_value=masked,
                        last4=last4,
                        scheme=scheme,
                        luhn_valid=luhn_valid,
                        stable_token=token,
                        ocr_confidence=mean_conf,
                        context_snippet=snippet,
                    )
                )
            else:
                # Generic regex mode
                normalized = normalize_generic(raw)
                masked, last4 = mask_generic(normalized)
                token = stable_token(_W_SECRET, rd.label, normalized)

                snippet = extract_context_snippet(
                    text=text,
                    start=start,
                    end=end,
                    replacement=masked,
                    window=60,
                )

                results.append(
                    WorkerMatch(
                        page_number=page_number_1based,
                        regex_label=rd.label,
                        category=rd.category,
                        masked_value=masked,
                        last4=last4,
                        scheme="",
                        luhn_valid=False,
                        stable_token=token,
                        ocr_confidence=mean_conf,
                        context_snippet=snippet,
                    )
                )

    return results


def scan_pdf_worker(staged_pdf_path: str) -> WorkerResult:
    """
    Worker function:
    - Opens staged PDF (NOT original folder)
    - OCRs every page (required)
    - Runs regex patterns
    - Returns masked/tokenized matches

    Parallelism model (required):
    - PDF-level: ProcessPoolExecutor (this function)
    - Page-level: ThreadPoolExecutor (OCR/search per page)
    """
    errors: List[str] = []
    matches: List[WorkerMatch] = []

    pages_total = get_pdf_page_count(staged_pdf_path) or 0
    pages_processed = 0

    if pages_total <= 0:
        errors.append("Unable to read page count (PDF may be corrupted or encrypted).")
        return WorkerResult(
            staged_path=staged_pdf_path,
            pages_total=pages_total,
            pages_processed=0,
            matches=[],
            errors=errors,
        )

    cancel = _W_CANCEL_EVENT

    # We pipeline rendering (single-thread) -> OCR/search (thread pool)
    # Why not render in threads too?
    # - Some PDF libraries are not thread-safe when sharing a document object.
    # - Rendering sequentially is predictable.
    # - OCR is the real heavyweight; we parallelize that safely.
    try:
        if HAVE_FITZ and fitz is not None:
            # (Extra safety) Silence again here; harmless if already silenced.
            silence_mupdf_logging()

            doc = fitz.open(staged_pdf_path)  # type: ignore[attr-defined]
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=_W_THREADS_PER_PDF) as tp:
                    pending: Dict[concurrent.futures.Future, int] = {}

                    for page_index in range(doc.page_count):
                        if cancel is not None and cancel.is_set():
                            break

                        pages_processed += 1  # we are attempting this page

                        # Render page to image in the main worker thread
                        try:
                            img = render_page_pymupdf(doc, page_index, _W_DPI)
                        except Exception as e:
                            errors.append(f"Render failed page {page_index + 1}: {e}")
                            continue

                        # Submit OCR/search work to thread pool.
                        fut = tp.submit(_ocr_image_to_text_and_conf, img)
                        pending[fut] = page_index + 1  # page number 1-based

                        # Keep a small cap of in-flight pages to avoid runaway memory usage.
                        if len(pending) >= (_W_THREADS_PER_PDF * 3):
                            done, _ = concurrent.futures.wait(
                                pending.keys(), return_when=concurrent.futures.FIRST_COMPLETED
                            )
                            for d in done:
                                pnum = pending.pop(d, None)
                                if pnum is None:
                                    continue
                                try:
                                    text, mean_conf = d.result()
                                    matches.extend(_search_text_for_patterns(text, pnum, mean_conf))
                                except Exception as e:
                                    errors.append(f"OCR failed page {pnum}: {e}")

                    # Drain remaining tasks
                    if pending:
                        done, _ = concurrent.futures.wait(pending.keys())
                        for d in done:
                            pnum = pending.pop(d, None)
                            if pnum is None:
                                continue
                            try:
                                text, mean_conf = d.result()
                                matches.extend(_search_text_for_patterns(text, pnum, mean_conf))
                            except Exception as e:
                                errors.append(f"OCR failed page {pnum}: {e}")
            finally:
                doc.close()

        else:
            # Fallback rendering using pdf2image (Poppler)
            if not HAVE_PDF2IMAGE or convert_from_path is None:
                errors.append("No PDF renderer available. Install PyMuPDF (pymupdf) or pdf2image+Poppler.")
                return WorkerResult(
                    staged_path=staged_pdf_path,
                    pages_total=pages_total,
                    pages_processed=0,
                    matches=[],
                    errors=errors,
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=_W_THREADS_PER_PDF) as tp:
                pending: Dict[concurrent.futures.Future, int] = {}

                for page_index in range(pages_total):
                    if cancel is not None and cancel.is_set():
                        break

                    pages_processed += 1

                    try:
                        img = render_page_pdf2image(staged_pdf_path, page_index, _W_DPI, _W_POPPLER_PATH)
                    except Exception as e:
                        errors.append(f"Render failed page {page_index + 1}: {e}")
                        continue

                    fut = tp.submit(_ocr_image_to_text_and_conf, img)
                    pending[fut] = page_index + 1

                    if len(pending) >= (_W_THREADS_PER_PDF * 3):
                        done, _ = concurrent.futures.wait(
                            pending.keys(), return_when=concurrent.futures.FIRST_COMPLETED
                        )
                        for d in done:
                            pnum = pending.pop(d, None)
                            if pnum is None:
                                continue
                            try:
                                text, mean_conf = d.result()
                                matches.extend(_search_text_for_patterns(text, pnum, mean_conf))
                            except Exception as e:
                                errors.append(f"OCR failed page {pnum}: {e}")

                if pending:
                    done, _ = concurrent.futures.wait(pending.keys())
                    for d in done:
                        pnum = pending.pop(d, None)
                        if pnum is None:
                            continue
                        try:
                            text, mean_conf = d.result()
                            matches.extend(_search_text_for_patterns(text, pnum, mean_conf))
                        except Exception as e:
                            errors.append(f"OCR failed page {pnum}: {e}")

    except Exception as e:
        # Catch-all so a single PDF doesn't crash the whole worker process.
        errors.append(f"Worker crashed on PDF: {e}")

    return WorkerResult(
        staged_path=staged_pdf_path,
        pages_total=pages_total,
        pages_processed=pages_processed,
        matches=matches,
        errors=errors,
    )


# -----------------------------
# Dependency checks (fail fast, but politely)
# -----------------------------

def find_tesseract_cmd() -> Optional[str]:
    """
    Find tesseract.exe on PATH or in common Windows install locations.

    Windows installers scatter tesseract around:
      C:\\Program Files\\Tesseract-OCR\\tesseract.exe      (UB-Mannheim, default)
      C:\\Program Files (x86)\\Tesseract-OCR\\tesseract.exe
      %LOCALAPPDATA%\\Programs\\Tesseract-OCR\\tesseract.exe (per-user install)
      C:\\ProgramData\\chocolatey\\bin\\tesseract.exe       (Chocolatey shim)
      %USERPROFILE%\\scoop\\shims\\tesseract.exe            (Scoop shim)
    """
    cmd = shutil.which("tesseract")
    if cmd:
        return cmd

    if not IS_WINDOWS:
        for c in ("/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract", "/usr/bin/tesseract"):
            if os.path.exists(c) and os.access(c, os.X_OK):
                return c
        return None

    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    localappdata = os.environ.get("LOCALAPPDATA", "")
    programdata = os.environ.get("ProgramData", r"C:\ProgramData")
    userprofile = os.environ.get("USERPROFILE", os.path.expanduser("~"))

    candidates = [
        os.path.join(program_files, "Tesseract-OCR", "tesseract.exe"),
        os.path.join(program_files_x86, "Tesseract-OCR", "tesseract.exe"),
        os.path.join(localappdata, "Programs", "Tesseract-OCR", "tesseract.exe") if localappdata else "",
        os.path.join(localappdata, "Tesseract-OCR", "tesseract.exe") if localappdata else "",
        os.path.join(programdata, "chocolatey", "bin", "tesseract.exe"),
        os.path.join(userprofile, "scoop", "shims", "tesseract.exe"),
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return None


def find_poppler_path() -> Optional[str]:
    """
    If pdf2image is used, it needs Poppler tools like 'pdftoppm.exe'.
    We locate the directory containing pdftoppm so pdf2image can find it.

    Common Windows layouts:
      - Chocolatey:  C:\\ProgramData\\chocolatey\\bin  (shims)
      - Manual zips: C:\\poppler\\Library\\bin, C:\\Program Files\\poppler-xx\\Library\\bin
      - Scoop:       %USERPROFILE%\\scoop\\shims
    """
    exe_name = "pdftoppm.exe" if IS_WINDOWS else "pdftoppm"

    found = shutil.which("pdftoppm")
    if found:
        return os.path.dirname(found)

    if not IS_WINDOWS:
        for d in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
            if os.path.exists(os.path.join(d, exe_name)):
                return d
        return None

    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    programdata = os.environ.get("ProgramData", r"C:\ProgramData")
    userprofile = os.environ.get("USERPROFILE", os.path.expanduser("~"))

    fixed_candidates = [
        os.path.join(programdata, "chocolatey", "bin"),
        os.path.join(userprofile, "scoop", "shims"),
        r"C:\poppler\Library\bin",
        r"C:\poppler\bin",
    ]
    for d in fixed_candidates:
        if os.path.exists(os.path.join(d, exe_name)):
            return d

    # Versioned unzips like C:\Program Files\poppler-24.08.0\Library\bin
    glob_patterns = [
        os.path.join(program_files, "poppler*", "Library", "bin"),
        os.path.join(program_files, "poppler*", "bin"),
        r"C:\poppler*\Library\bin",
        r"C:\poppler*\bin",
    ]
    for pat in glob_patterns:
        for d in sorted(glob.glob(pat), reverse=True):  # prefer newest version
            if os.path.exists(os.path.join(d, exe_name)):
                return d

    return None


def dependency_report() -> Tuple[bool, str, Optional[str], Optional[str]]:
    """
    Returns:
      (ok, report_text, tesseract_cmd, poppler_path)
    """
    issues: List[str] = []

    # Required for OCR
    if not HAVE_PIL:
        issues.append("Missing Python package: Pillow (PIL). Install: pip install pillow")
    if not HAVE_PYTESSERACT:
        issues.append("Missing Python package: pytesseract. Install: pip install pytesseract")

    tesseract_cmd = find_tesseract_cmd()
    if not tesseract_cmd:
        issues.append(
            "Missing system binary: tesseract. Install: winget install UB-Mannheim.TesseractOCR "
            "(or: choco install tesseract)"
        )

    # Rendering requirement
    if not HAVE_FITZ:
        # If no PyMuPDF, we need pdf2image + poppler.
        if not HAVE_PDF2IMAGE:
            issues.append(
                "Missing PDF renderer. Install PyMuPDF (recommended): pip install pymupdf "
                "OR install pdf2image: pip install pdf2image"
            )
        poppler_path = find_poppler_path()
        if HAVE_PDF2IMAGE and not poppler_path:
            issues.append(
                "Poppler not found for pdf2image. Install: choco install poppler "
                "(or unzip a poppler-windows release and put its Library\\bin on PATH)"
            )
    else:
        poppler_path = find_poppler_path()  # optional, not required

    # Page counter fallback
    if not HAVE_FITZ and not HAVE_PYPDF:
        issues.append("Missing page counter. Install pypdf: pip install pypdf (or install pymupdf).")

    if issues:
        report = "Cannot start scanning due to missing dependencies:\n\n- " + "\n- ".join(issues)
        report += "\n\nThis app is production-minded: it refuses to run half-broken."
        return (False, report, tesseract_cmd, poppler_path)

    report = "All required dependencies look good."
    return (True, report, tesseract_cmd, poppler_path)


# -----------------------------
# Preflight + staging pass (main process, background thread)
# -----------------------------

def stage_and_preflight(
    source_folder: str,
    staging_root: str,
    cancel_event: threading.Event,
    log: Any,
) -> Tuple[Dict[str, StagedPDF], PreflightStats]:
    """
    Walk the source folder (streaming via os.walk), stage PDFs, compute stats.

    IMPORTANT RULE:
    - We do NOT OCR or regex scan originals.
    - We stage first, then later scan staged copies/links only.

    Windows notes:
    - Path comparisons use os.path.normcase because NTFS paths are
      case-insensitive ("C:\\Users" == "c:\\users").
    - We walk with the long-path form so folder trees deeper than MAX_PATH
      are fully enumerated instead of silently truncated.
    """
    start = time.time()
    ensure_staging_hidden(staging_root)

    staged_map: Dict[str, StagedPDF] = {}
    stats = PreflightStats()

    staging_norm = os.path.normcase(os.path.abspath(staging_root))
    walk_root = win_long_path(os.path.abspath(source_folder)) if IS_WINDOWS else source_folder

    # Walk streaming; do not build a giant file list first.
    for root, dirs, files in os.walk(walk_root, topdown=True, followlinks=False):
        if cancel_event.is_set():
            break

        # Strip a long-path prefix off for display + CSV so filenames stay readable.
        display_root = root
        if display_root.startswith("\\\\?\\UNC\\"):
            display_root = "\\\\" + display_root[8:]
        elif display_root.startswith("\\\\?\\"):
            display_root = display_root[4:]

        # Skip staging folder if user picks a parent of it by accident.
        # (Prevents self-recursion into our cache.)
        try:
            root_norm = os.path.normcase(os.path.abspath(display_root))
            if root_norm.startswith(staging_norm):
                dirs[:] = []  # prune descent entirely
                continue
        except Exception:
            pass

        for name in files:
            if cancel_event.is_set():
                break

            if not name.lower().endswith(".pdf"):
                continue

            stats.total_pdf_files += 1
            original_path = os.path.join(display_root, name)

            # Stage PDF
            try:
                file_hash, staged_path, bytes_added, method = stage_pdf(original_path, staging_root)
            except Exception as e:
                stats.unreadable_pdfs += 1
                log(f"[STAGE] Failed: {original_path} ({e})")
                continue

            if method == 0:
                stats.staging_files_reused += 1
                staged_method = "reused"
            elif method == 1:
                stats.staging_files_hardlinked += 1
                staged_method = "hardlink"
            else:
                stats.staging_files_copied += 1
                staged_method = "copy"

            stats.staging_bytes_added += int(bytes_added)

            # Get size + page count from staged file (not original).
            try:
                size_bytes = int(os.path.getsize(staged_path))
            except Exception:
                size_bytes = 0

            page_count = get_pdf_page_count(staged_path)
            if page_count is None or page_count <= 0:
                stats.unreadable_pdfs += 1
                log(f"[PREFLIGHT] Unreadable PDF pages (skipping): {original_path}")
                continue

            # Build deduped mapping.
            if file_hash not in staged_map:
                staged_map[file_hash] = StagedPDF(
                    file_hash=file_hash,
                    staged_path=staged_path,
                    size_bytes=size_bytes,
                    page_count=int(page_count),
                    originals=[original_path],
                    staged_method=staged_method,
                    bytes_added=int(bytes_added),
                )
            else:
                staged_map[file_hash].originals.append(original_path)

            # Total pages counting duplicates (what the user *has*),
            # even if we later dedupe OCR work.
            stats.total_pages_all_files += int(page_count)

            if stats.total_pdf_files % 250 == 0:
                log(f"[PREFLIGHT] Found {stats.total_pdf_files} PDFs so far...")

    stats.unique_pdf_files = len(staged_map)
    stats.total_pages_unique = sum(p.page_count for p in staged_map.values())
    stats.total_unique_size_bytes = sum(p.size_bytes for p in staged_map.values())
    stats.elapsed_seconds = time.time() - start

    return (staged_map, stats)


# -----------------------------
# GUI Application (Tkinter)
# -----------------------------

class RegMinerApp:
    """
    Tkinter GUI app.

    Design principles:
    - GUI stays responsive: heavy work runs in a background thread + worker processes.
    - Cancellation is cooperative and safe: we stop submitting, signal workers, ignore late results.
    - Predictable concurrency: capped process workers and per-PDF OCR threads.
    """

    def __init__(self, root: Any) -> None:
        self.root = root

        # Thread-safe queue for messages from background pipeline -> GUI
        self.ui_queue: "queue.Queue[Dict[str, Any]]" = queue.Queue()

        # Confirmation requests from background thread
        self._confirm_lock = threading.Lock()
        self._pending_confirms: Dict[str, Dict[str, Any]] = {}

        # Run state
        self.source_folder: str = ""
        self.output_csv: str = ""
        self.patterns: List[RegexDefinition] = []
        self.fast_mode_var = None
        self.dpi_var = None

        self.running = False
        self.cancel_event = threading.Event()

        # Multiprocessing cancellation event (created during scan)
        self.mp_cancel_event = None
        self.tesseract_cmd: Optional[str] = None
        self.poppler_path: Optional[str] = None

        # Preflight stats
        self.total_pages_unique = 0
        self.pages_done = 0
        self.scan_start_time = 0.0

        self._build_ui()
        self._install_menus()

        # Poll queue periodically for status updates.
        self.root.after(100, self._poll_ui_queue)

    # ---------------- UI building ----------------

    def _build_ui(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        self.root.title(APP_NAME)

        main = ttk.Frame(self.root, padding=12)
        main.grid(row=0, column=0, sticky="nsew")

        self.root.columnconfigure(0, weight=1)
        self.root.rowconfigure(0, weight=1)
        main.columnconfigure(0, weight=1)

        # Source folder section
        src_frame = ttk.LabelFrame(main, text="Source", padding=10)
        src_frame.grid(row=0, column=0, sticky="ew")
        src_frame.columnconfigure(1, weight=1)

        ttk.Button(src_frame, text="Select source folder", command=self.on_select_folder).grid(row=0, column=0, sticky="w")

        self.source_label = ttk.Label(src_frame, text="No folder selected")
        self.source_label.grid(row=0, column=1, sticky="ew", padx=(10, 0))

        # Patterns section
        pat_frame = ttk.LabelFrame(main, text="Patterns", padding=10)
        pat_frame.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        pat_frame.columnconfigure(0, weight=1)

        btn_row = ttk.Frame(pat_frame)
        btn_row.grid(row=0, column=0, sticky="ew")
        ttk.Button(btn_row, text="Add regex", command=self.on_add_regex).grid(row=0, column=0, sticky="w")
        ttk.Button(btn_row, text="Add CC presets", command=self.on_add_cc_presets).grid(row=0, column=1, sticky="w", padx=(10, 0))

        list_row = ttk.Frame(pat_frame)
        list_row.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        list_row.columnconfigure(0, weight=1)

        self.pattern_list = tk.Listbox(list_row, height=6)
        self.pattern_list.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(list_row, orient="vertical", command=self.pattern_list.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.pattern_list.configure(yscrollcommand=scroll.set)

        # Options section
        opt_frame = ttk.LabelFrame(main, text="OCR Options", padding=10)
        opt_frame.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        opt_frame.columnconfigure(1, weight=1)

        self.fast_mode_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt_frame, text="FAST MODE (digits-optimized OCR)", variable=self.fast_mode_var).grid(
            row=0, column=0, sticky="w"
        )

        ttk.Label(opt_frame, text="DPI:").grid(row=0, column=1, sticky="e", padx=(10, 0))
        self.dpi_var = tk.IntVar(value=DEFAULT_DPI)
        dpi_spin = ttk.Spinbox(opt_frame, from_=100, to=400, increment=25, textvariable=self.dpi_var, width=6)
        dpi_spin.grid(row=0, column=2, sticky="w", padx=(6, 0))

        # Run section
        run_frame = ttk.LabelFrame(main, text="Run", padding=10)
        run_frame.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        run_frame.columnconfigure(1, weight=1)

        self.run_button = ttk.Button(run_frame, text="Run", command=self.on_run)
        self.run_button.grid(row=0, column=0, sticky="w")

        self.cancel_button = ttk.Button(run_frame, text="Cancel", command=self.on_cancel, state="disabled")
        self.cancel_button.grid(row=0, column=1, sticky="w", padx=(10, 0))

        self.pages_label = ttk.Label(run_frame, text="Pages: -")
        self.pages_label.grid(row=1, column=0, sticky="w", pady=(6, 0))

        self.time_label = ttk.Label(run_frame, text="Elapsed: -   ETA: -")
        self.time_label.grid(row=1, column=1, sticky="w", pady=(6, 0))

        self.progress = ttk.Progressbar(run_frame, mode="determinate", maximum=1, value=0)
        self.progress.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))

        # Log section
        log_frame = ttk.LabelFrame(main, text="Status log", padding=10)
        log_frame.grid(row=4, column=0, sticky="nsew", pady=(10, 0))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        main.rowconfigure(4, weight=1)

        self.log_text = tk.Text(log_frame, height=12, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

    def _install_menus(self) -> None:
        """
        A small menu adds the "cleanable staging directory" requirement.
        We do not add extra buttons beyond the ones you requested.
        """
        import tkinter as tk

        menubar = tk.Menu(self.root)
        file_menu = tk.Menu(menubar, tearoff=False)

        file_menu.add_command(label="Clean staging directory…", command=self.on_clean_staging)
        file_menu.add_command(label="Open staging folder in Explorer", command=self.on_open_staging)
        file_menu.add_separator()
        file_menu.add_command(label="Exit", command=self.root.quit)

        menubar.add_cascade(label="File", menu=file_menu)
        self.root.config(menu=menubar)

    # ---------------- GUI helpers ----------------

    def log(self, msg: str) -> None:
        """Append a message to the log panel."""
        import tkinter as tk

        timestamp = time.strftime("%H:%M:%S")
        line = f"[{timestamp}] {msg}\n"

        self.log_text.configure(state="normal")
        self.log_text.insert(tk.END, line)
        self.log_text.see(tk.END)
        self.log_text.configure(state="disabled")

    def _update_pattern_list(self) -> None:
        self.pattern_list.delete(0, "end")
        for p in self.patterns:
            extra = ""
            if p.treat_as_pan:
                extra = f" (PAN; expected={p.expected_scheme or 'any'})"
            self.pattern_list.insert("end", f"{p.label} | {p.category} | {p.pattern}{extra}")

    def _set_running_state(self, running: bool) -> None:
        """Enable/disable buttons appropriately."""
        self.running = running
        if running:
            self.run_button.configure(state="disabled")
            self.cancel_button.configure(state="normal")
        else:
            self.run_button.configure(state="normal")
            self.cancel_button.configure(state="disabled")

    def _set_progress(self, done: int, total: int) -> None:
        if total <= 0:
            total = 1
        self.progress.configure(maximum=total, value=done)
        self.pages_label.configure(text=f"Pages: {done} / {total}")

        # ETA calculation.
        if self.scan_start_time > 0 and done > 0:
            elapsed = time.time() - self.scan_start_time
            rate = done / max(elapsed, 0.001)
            remaining = max(total - done, 0)
            eta = remaining / max(rate, 0.0001)
            self.time_label.configure(text=f"Elapsed: {human_duration(elapsed)}   ETA: {human_duration(eta)}")
        elif self.scan_start_time > 0:
            elapsed = time.time() - self.scan_start_time
            self.time_label.configure(text=f"Elapsed: {human_duration(elapsed)}   ETA: -")

    def _poll_ui_queue(self) -> None:
        """Periodic queue poll; keeps GUI responsive without threads touching Tk directly."""
        try:
            while True:
                msg = self.ui_queue.get_nowait()
                mtype = msg.get("type")

                if mtype == "log":
                    self.log(msg.get("message", ""))

                elif mtype == "preflight_done":
                    stats: PreflightStats = msg["stats"]
                    self.total_pages_unique = stats.total_pages_unique
                    self.pages_label.configure(text=f"Pages: 0 / {self.total_pages_unique}")
                    self.progress.configure(maximum=max(self.total_pages_unique, 1), value=0)

                elif mtype == "confirm":
                    token = msg["token"]
                    title = msg["title"]
                    body = msg["message"]
                    import tkinter.messagebox as messagebox
                    resp = messagebox.askyesno(title, body)
                    with self._confirm_lock:
                        if token in self._pending_confirms:
                            self._pending_confirms[token]["response"] = bool(resp)
                            self._pending_confirms[token]["event"].set()

                elif mtype == "progress":
                    self.pages_done = int(msg.get("pages_done", 0))
                    total = int(msg.get("total_pages", self.total_pages_unique))
                    self._set_progress(self.pages_done, total)

                elif mtype == "scan_done":
                    summary = msg.get("summary", "")
                    self.log(summary)
                    import tkinter.messagebox as messagebox
                    messagebox.showinfo(APP_NAME, summary)
                    self._set_running_state(False)

                elif mtype == "scan_cancelled":
                    summary = msg.get("summary", "Scan cancelled.")
                    self.log(summary)
                    import tkinter.messagebox as messagebox
                    messagebox.showwarning(APP_NAME, summary)
                    self._set_running_state(False)

                elif mtype == "scan_error":
                    err = msg.get("message", "Unknown error.")
                    self.log(err)
                    import tkinter.messagebox as messagebox
                    messagebox.showerror(APP_NAME, err)
                    self._set_running_state(False)

        except queue.Empty:
            pass

        self.root.after(100, self._poll_ui_queue)

    def request_confirmation(self, title: str, message: str) -> bool:
        """
        Called from background thread to request a GUI confirmation dialog.
        This blocks the background thread until the user responds, but GUI stays live.
        """
        token = base64.urlsafe_b64encode(os.urandom(9)).decode("ascii").rstrip("=")
        ev = threading.Event()
        with self._confirm_lock:
            self._pending_confirms[token] = {"event": ev, "response": False}
        self.ui_queue.put({"type": "confirm", "token": token, "title": title, "message": message})
        ev.wait()
        with self._confirm_lock:
            resp = bool(self._pending_confirms.get(token, {}).get("response", False))
            self._pending_confirms.pop(token, None)
        return resp

    # ---------------- Button handlers ----------------

    def on_select_folder(self) -> None:
        from tkinter import filedialog

        folder = filedialog.askdirectory(title="Select source folder")
        if folder:
            # Tk returns forward slashes on Windows; normalize for display + CSV.
            folder = os.path.normpath(folder)
            self.source_folder = folder
            self.source_label.configure(text=folder)
            self.log(f"Selected source folder: {folder}")

    def on_add_cc_presets(self) -> None:
        existing = {p.label for p in self.patterns}
        added = 0
        for p in pci_presets():
            if p.label not in existing:
                self.patterns.append(p)
                added += 1
        self._update_pattern_list()
        self.log(f"Added {added} PCI PAN preset pattern(s).")

    def on_add_regex(self) -> None:
        import tkinter as tk
        from tkinter import ttk, messagebox

        win = tk.Toplevel(self.root)
        win.title("Add regex")
        win.transient(self.root)
        win.grab_set()

        frm = ttk.Frame(win, padding=12)
        frm.grid(row=0, column=0, sticky="nsew")
        frm.columnconfigure(1, weight=1)

        ttk.Label(frm, text="Label:").grid(row=0, column=0, sticky="w")
        label_var = tk.StringVar(value=f"Custom_{len(self.patterns) + 1}")
        ttk.Entry(frm, textvariable=label_var).grid(row=0, column=1, sticky="ew")

        ttk.Label(frm, text="Category:").grid(row=1, column=0, sticky="w", pady=(8, 0))
        cat_var = tk.StringVar(value="CUSTOM")
        ttk.Entry(frm, textvariable=cat_var).grid(row=1, column=1, sticky="ew", pady=(8, 0))

        ttk.Label(frm, text="Regex pattern:").grid(row=2, column=0, sticky="w", pady=(8, 0))
        pat_var = tk.StringVar(value=r"\b\d{6,}\b")
        ttk.Entry(frm, textvariable=pat_var).grid(row=2, column=1, sticky="ew", pady=(8, 0))

        pan_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(frm, text="Treat as PAN (strip separators + Luhn + scheme)", variable=pan_var).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(10, 0)
        )

        expected_var = tk.StringVar(value="")
        ttk.Label(frm, text="Expected scheme (optional):").grid(row=4, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(frm, textvariable=expected_var).grid(row=4, column=1, sticky="ew", pady=(8, 0))

        btns = ttk.Frame(frm)
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ok_btn = ttk.Button(btns, text="Add")
        cancel_btn = ttk.Button(btns, text="Cancel", command=win.destroy)
        ok_btn.grid(row=0, column=0, padx=(0, 10))
        cancel_btn.grid(row=0, column=1)

        def do_add() -> None:
            label = label_var.get().strip()
            cat = cat_var.get().strip() or "CUSTOM"
            pat = pat_var.get().strip()
            treat_pan = bool(pan_var.get())
            exp = expected_var.get().strip() or None

            if not label:
                messagebox.showerror(APP_NAME, "Label cannot be empty.")
                return
            if not pat:
                messagebox.showerror(APP_NAME, "Regex pattern cannot be empty.")
                return

            try:
                re.compile(pat)
            except re.error as e:
                messagebox.showerror(APP_NAME, f"Invalid regex:\n{e}")
                return

            self.patterns.append(
                RegexDefinition(
                    label=label,
                    category=cat,
                    pattern=pat,
                    treat_as_pan=treat_pan,
                    expected_scheme=exp,
                )
            )
            self._update_pattern_list()
            self.log(f"Added regex: {label}")
            win.destroy()

        ok_btn.configure(command=do_add)

        self.root.update_idletasks()
        x = self.root.winfo_x() + 60
        y = self.root.winfo_y() + 60
        win.geometry(f"+{x}+{y}")

    def on_open_staging(self) -> None:
        """Open the staging cache in File Explorer (handy for spot-checks)."""
        staging_root = DEFAULT_STAGING_DIR
        ensure_staging_hidden(staging_root)
        try:
            if IS_WINDOWS:
                os.startfile(staging_root)  # type: ignore[attr-defined]
            else:
                import subprocess
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", staging_root])
        except Exception as e:
            self.log(f"Could not open staging folder: {e}")

    def on_clean_staging(self) -> None:
        from tkinter import messagebox

        if self.running:
            messagebox.showwarning(APP_NAME, "Cannot clean staging while a scan is running.")
            return

        staging_root = DEFAULT_STAGING_DIR
        if not os.path.exists(staging_root):
            messagebox.showinfo(APP_NAME, "Staging directory does not exist yet.")
            return

        ok = messagebox.askyesno(
            APP_NAME,
            "This will remove all staged PDFs (cache) and keep only the secret key.\n\nProceed?",
        )
        if not ok:
            return

        kept = {SECRET_KEY_FILENAME.lower(), "readme_staging.txt"}
        removed_files = 0
        removed_dirs = 0

        for root, dirs, files in os.walk(staging_root, topdown=False):
            for f in files:
                # NTFS is case-insensitive; compare accordingly.
                if f.lower() in kept:
                    continue
                path = os.path.join(root, f)
                try:
                    os.remove(path)
                    removed_files += 1
                except Exception:
                    pass
            for d in dirs:
                path = os.path.join(root, d)
                try:
                    os.rmdir(path)
                    removed_dirs += 1
                except Exception:
                    pass

        self.log(f"Cleaned staging: removed {removed_files} files, {removed_dirs} dirs.")
        messagebox.showinfo(APP_NAME, "Staging directory cleaned.")

    def on_cancel(self) -> None:
        if not self.running:
            return
        self.cancel_event.set()
        if self.mp_cancel_event is not None:
            try:
                self.mp_cancel_event.set()
            except Exception:
                pass
        self.log("Cancellation requested. Stopping safely (no process killing).")

    def on_run(self) -> None:
        from tkinter import filedialog, messagebox

        if self.running:
            return

        if not self.source_folder:
            messagebox.showerror(APP_NAME, "Select a source folder first.")
            return

        if not self.patterns:
            messagebox.showerror(APP_NAME, "Add at least one regex pattern (or PCI presets) first.")
            return

        out = filedialog.asksaveasfilename(
            title="Save results CSV",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv")],
        )
        if not out:
            return

        self.output_csv = os.path.normpath(out)
        self.cancel_event.clear()
        self.pages_done = 0
        self.total_pages_unique = 0
        self.progress.configure(value=0, maximum=1)

        self._set_running_state(True)
        self.scan_start_time = 0.0
        self.time_label.configure(text="Elapsed: -   ETA: -")

        fast_mode = bool(self.fast_mode_var.get())
        dpi = int(self.dpi_var.get())

        t = threading.Thread(
            target=self._pipeline_thread,
            args=(self.source_folder, self.output_csv, fast_mode, dpi),
            daemon=True,
        )
        t.start()

    # ---------------- Pipeline thread ----------------

    def _pipeline_thread(self, source: str, output_csv: str, fast_mode: bool, dpi: int) -> None:
        """
        The full run lifecycle:
        - Dependency check
        - Preflight staging + stats
        - Confirmation dialog
        - OCR+regex scan using process pool
        - CSV streaming output
        - Final summary
        """
        try:
            ok, report, tesseract_cmd, poppler_path = dependency_report()
            if not ok:
                self.ui_queue.put({"type": "scan_error", "message": report})
                return

            self.tesseract_cmd = tesseract_cmd
            self.poppler_path = poppler_path

            staging_root = DEFAULT_STAGING_DIR
            ensure_staging_hidden(staging_root)
            secret = load_or_create_secret_key(staging_root)

            self.ui_queue.put({"type": "log", "message": f"Staging root: {staging_root}"})
            self.ui_queue.put({"type": "log", "message": "Starting preflight (walk + stage + page count)..."})

            staged_map, stats = stage_and_preflight(
                source_folder=source,
                staging_root=staging_root,
                cancel_event=self.cancel_event,
                log=lambda m: self.ui_queue.put({"type": "log", "message": m}),
            )

            if self.cancel_event.is_set():
                self.ui_queue.put({"type": "scan_cancelled", "summary": "Cancelled during preflight."})
                return

            self.ui_queue.put({"type": "preflight_done", "stats": stats})

            tmin, tmax = estimate_ocr_time_range(stats.total_pages_unique, fast_mode)
            free = 0
            try:
                du = shutil.disk_usage(staging_root)
                free = int(du.free)
            except Exception:
                free = 0

            preflight_msg = (
                f"Preflight results:\n\n"
                f"Total PDF files found: {stats.total_pdf_files}\n"
                f"Unique PDFs (by content hash): {stats.unique_pdf_files}\n"
                f"Unreadable PDFs skipped: {stats.unreadable_pdfs}\n\n"
                f"Total pages (all files): {stats.total_pages_all_files}\n"
                f"Total pages (unique OCR workload): {stats.total_pages_unique}\n\n"
                f"Unique PDF size: {human_bytes(stats.total_unique_size_bytes)}\n"
                f"Staging bytes added this run: {human_bytes(stats.staging_bytes_added)}\n"
                f"Staging methods: {stats.staging_files_hardlinked} hardlinked, "
                f"{stats.staging_files_copied} copied, {stats.staging_files_reused} reused\n\n"
                f"Estimated OCR time (unique pages): {human_duration(tmin)} to {human_duration(tmax)}\n"
            )
            if free > 0:
                preflight_msg += f"Free disk in staging volume: {human_bytes(free)}\n"
                if stats.staging_bytes_added > free:
                    preflight_msg += "\nWARNING: Estimated staging bytes exceed free space.\n"

            preflight_msg += "\nProceed with OCR + regex scanning?"

            proceed = self.request_confirmation(APP_NAME, preflight_msg)
            if not proceed:
                self.ui_queue.put({"type": "scan_cancelled", "summary": "User declined after preflight."})
                return

            self.scan_start_time = time.time()
            self.ui_queue.put({"type": "log", "message": "Starting OCR + regex scan..."})

            patterns_serialized = [
                {
                    "label": p.label,
                    "category": p.category,
                    "pattern": p.pattern,
                    "treat_as_pan": p.treat_as_pan,
                    "expected_scheme": p.expected_scheme,
                }
                for p in self.patterns
            ]

            cpu = os.cpu_count() or 4

            # Process workers:
            # - cpu-1 keeps Windows + the GUI responsive
            # - cap at 8: predictable + avoids thermal throttling misery
            # - workers also run at BELOW_NORMAL priority (see worker_init)
            max_proc = max(1, min(max(1, cpu - 1), 8))

            # Threads per PDF worker:
            # - keep overall OCR threads ~ cpu-ish
            threads_per_pdf = max(1, min(4, max(1, cpu // max_proc)))

            self.ui_queue.put({"type": "log", "message": f"CPU: {cpu}, PDF worker processes: {max_proc}, OCR threads/PDF: {threads_per_pdf}"})

            # "spawn" is the only start method on Windows anyway; being explicit
            # keeps behavior identical if this file ever runs elsewhere.
            ctx = mp.get_context("spawn")
            self.mp_cancel_event = ctx.Event()

            total_pages = stats.total_pages_unique
            pages_done = 0
            matches_written = 0
            pdfs_done = 0
            errors_total = 0

            staged_by_path: Dict[str, StagedPDF] = {v.staged_path: v for v in staged_map.values()}

            max_pending = max_proc * 2

            # utf-8-sig BOM so Excel on Windows opens the CSV with correct
            # encoding by default (plain utf-8 shows mojibake for non-ASCII).
            with open(output_csv, "w", newline="", encoding="utf-8-sig") as fcsv:
                writer = csv.writer(fcsv)
                writer.writerow(CSV_HEADER)
                fcsv.flush()

                with concurrent.futures.ProcessPoolExecutor(
                    max_workers=max_proc,
                    mp_context=ctx,
                    initializer=worker_init,
                    initargs=(
                        patterns_serialized,
                        fast_mode,
                        dpi,
                        secret,
                        self.mp_cancel_event,
                        self.tesseract_cmd,
                        self.poppler_path,
                        threads_per_pdf,
                        DEFAULT_TESS_LANG,
                    ),
                ) as executor:

                    it = iter(staged_map.values())
                    pending: Dict[concurrent.futures.Future, str] = {}

                    def submit_more() -> None:
                        nonlocal it, pending
                        while not self.cancel_event.is_set() and len(pending) < max_pending:
                            try:
                                spdf = next(it)
                            except StopIteration:
                                break
                            fut = executor.submit(scan_pdf_worker, spdf.staged_path)
                            pending[fut] = spdf.staged_path

                    submit_more()

                    ignore_results = False

                    while pending:
                        if self.cancel_event.is_set():
                            ignore_results = True
                            try:
                                self.mp_cancel_event.set()
                            except Exception:
                                pass

                        done, _ = concurrent.futures.wait(
                            pending.keys(),
                            return_when=concurrent.futures.FIRST_COMPLETED,
                        )

                        for fut in done:
                            staged_path = pending.pop(fut, None)
                            if staged_path is None:
                                continue

                            spdf = staged_by_path.get(staged_path)

                            try:
                                res: WorkerResult = fut.result()
                            except Exception as e:
                                errors_total += 1
                                if spdf is not None:
                                    pages_done += spdf.page_count
                                self.ui_queue.put({"type": "log", "message": f"[ERROR] Worker failed: {staged_path} ({e})"})
                                self.ui_queue.put({"type": "progress", "pages_done": pages_done, "total_pages": total_pages})
                                continue

                            pdfs_done += 1
                            errors_total += len(res.errors)

                            pages_done += int(res.pages_processed or 0)
                            self.ui_queue.put({"type": "progress", "pages_done": pages_done, "total_pages": total_pages})

                            if res.errors:
                                for e in res.errors[:3]:
                                    self.ui_queue.put({"type": "log", "message": f"[PDF ERROR] {os.path.basename(staged_path)}: {e}"})
                                if len(res.errors) > 3:
                                    self.ui_queue.put({"type": "log", "message": f"[PDF ERROR] {os.path.basename(staged_path)}: (+{len(res.errors) - 3} more)"})

                            if ignore_results:
                                continue

                            if spdf is None:
                                spdf = StagedPDF(file_hash="", staged_path=staged_path, size_bytes=0, page_count=res.pages_total, originals=[staged_path])

                            for m in res.matches:
                                for orig in spdf.originals:
                                    writer.writerow([
                                        orig,
                                        m.page_number,
                                        m.regex_label,
                                        m.category,
                                        m.masked_value,
                                        m.last4,
                                        m.scheme,
                                        "true" if m.luhn_valid else "false",
                                        m.stable_token,
                                        f"{m.ocr_confidence:.2f}" if m.ocr_confidence is not None else "",
                                        m.context_snippet,
                                    ])
                                    matches_written += 1

                            if matches_written % 250 == 0:
                                fcsv.flush()

                        submit_more()

                    if self.cancel_event.is_set():
                        executor.shutdown(wait=True, cancel_futures=True)

            elapsed = time.time() - self.scan_start_time
            if self.cancel_event.is_set():
                summary = (
                    f"Scan cancelled.\n\n"
                    f"PDFs completed (unique): {pdfs_done} / {stats.unique_pdf_files}\n"
                    f"Pages processed (unique): {min(pages_done, total_pages)} / {total_pages}\n"
                    f"Matches written: {matches_written}\n"
                    f"Errors: {errors_total}\n"
                    f"Elapsed: {human_duration(elapsed)}\n\n"
                    f"Partial CSV saved to:\n{output_csv}"
                )
                self.ui_queue.put({"type": "scan_cancelled", "summary": summary})
            else:
                summary = (
                    f"Scan complete.\n\n"
                    f"Total PDFs found: {stats.total_pdf_files}\n"
                    f"Unique PDFs scanned: {stats.unique_pdf_files}\n"
                    f"Unreadable PDFs skipped: {stats.unreadable_pdfs}\n\n"
                    f"Total pages scanned (unique): {total_pages}\n"
                    f"Matches written: {matches_written}\n"
                    f"Errors: {errors_total}\n"
                    f"Elapsed: {human_duration(elapsed)}\n\n"
                    f"Results saved to:\n{output_csv}"
                )
                self.ui_queue.put({"type": "scan_done", "summary": summary})

        except Exception as e:
            self.ui_queue.put({"type": "scan_error", "message": f"Fatal error: {e}"})


# -----------------------------
# Main entry point
# -----------------------------

def enable_windows_dpi_awareness() -> None:
    """
    Tell Windows this process is DPI-aware so Tkinter renders crisp text
    on high-DPI displays (150%/200% scaling) instead of blurry upscaling.
    Must be called BEFORE the Tk root window is created.
    """
    if not IS_WINDOWS:
        return
    try:
        # Per-Monitor v2 (Windows 10 1703+)
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            # Fallback: system DPI aware (Vista+)
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def main() -> None:
    """
    Start the Tkinter app.

    Important multiprocessing note (Windows):
    - Windows always uses the "spawn" start method: every worker process
      re-imports this module from scratch. The __main__ guard below is
      therefore MANDATORY — without it, each worker would open its own
      copy of the GUI. mp.freeze_support() additionally keeps things sane
      if you later bundle this with PyInstaller into a .exe.
    """
    import tkinter as tk
    from tkinter import messagebox

    enable_windows_dpi_awareness()

    ok, report, _, _ = dependency_report()

    root = tk.Tk()
    app = RegMinerApp(root)

    # Silence MuPDF in the main process too (keeps consoles clean during preflight, etc.)
    silence_mupdf_logging()

    if not ok:
        app.log(report)
        messagebox.showwarning(APP_NAME, report)

    try:
        root.geometry("980x720")
        root.minsize(820, 600)
    except Exception:
        pass

    root.mainloop()


if __name__ == "__main__":
    mp.freeze_support()
    main()