# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Setup

```bash
# Activate the venv (Python 3.14)
source .venv/bin/activate

# Install Python dependencies
pip install pymupdf pillow pytesseract pypdf

# Install system dependency (macOS)
brew install tesseract

# Optional fallback renderer (if PyMuPDF not used)
brew install poppler
pip install pdf2image
```

## Running the apps

```bash
# PDF region number extractor (draw rectangles → extract numbers → CSV)
python tk_pdf_extractor_pro.py

# PCI/regex PDF scanner (OCR every page → match patterns → masked CSV)
python regminer.py
```

There is no test suite or linter configured.

## Architecture

### `tk_pdf_extractor_pro.py` — PDF Number Extractor

Single-file Tkinter app. The user visually draws rectangle regions on a PDF preview canvas, then runs extraction across a batch of PDFs to collect numbers from those regions into a CSV.

**Region modes** (`RectAbs`, `RectRel`, `RectLetter`): regions can be stored as absolute points, relative percentages of page size, or mapped to a 612×792 letter baseline (scale-invariant across page sizes). All three serialize/deserialize via JSON presets.

**Extraction flow**: `on_run` → `_process_pdf` per file → `_rect_to_page_rect` converts region mode to a `fitz.Rect` → `page.get_text(clip=rect)` extracts text → `_parse_numbers` applies `NUMBER_RE` regex → optional OCR fallback via `_ocr_clip`.

### `regminer.py` — OCR + Regex PDF Scanner

Single-file Tkinter app designed for scanning large collections of PDFs (potentially thousands of files) for sensitive patterns (PCI PANs, custom regexes). `reg.py` is an earlier draft of the same app — `regminer.py` is the current version.

**Privacy model**: raw matched values are never written to CSV. Every match is masked (e.g. `************1111`) and HMAC-tokenized using a per-machine secret key stored at `~/.regminer_staging.noindex/regminer_secret.key`.

**Staging layer**: PDFs are never scanned from their source location. They are first staged to `~/.regminer_staging.noindex/<ab>/<cd>/<sha256>.pdf` using hard-link (preferred) or atomic copy. SHA-256 content-hashing deduplicates identical files so OCR runs only once per unique file.

**Parallelism model**: two layers —
- **PDF-level**: `ProcessPoolExecutor` with `spawn` context (up to `cpu-1`, capped at 8); each process runs `scan_pdf_worker`
- **Page-level**: `ThreadPoolExecutor` inside each worker for concurrent OCR (rendering stays single-threaded per document since PyMuPDF document objects are not thread-safe)

**Concurrency sizing** (in `_pipeline_thread`): `max_proc = min(cpu-1, 8)`, `threads_per_pdf = min(4, cpu // max_proc)`. In-flight futures are bounded to `max_proc * 2` to prevent memory blowup on large collections.

**Cancellation**: cooperative — `threading.Event` for the GUI thread, `multiprocessing.Event` for worker processes. Workers check the cancel event between pages.

**GUI thread safety**: all background → UI communication goes through `self.ui_queue` (a `queue.Queue`). The GUI polls it every 100ms via `root.after`. Confirmation dialogs from background threads use a token-based blocking pattern (`request_confirmation`).

**PCI PAN handling**: `pci_presets()` defines Visa/Mastercard/AmEx/Discover regexes. Matches go through `luhn_check` + `detect_scheme` + `mask_pan`. Generic patterns use `mask_generic` (masks all but last 4 chars).
