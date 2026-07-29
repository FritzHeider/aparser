# aparse

Desktop tools for finding sensitive data in document collections.

## RegMiner — OCR + regex PDF scanner

`regminer.py` (and `winminer.py`, a byte-identical copy) is a Tkinter app that OCRs
**every page** of every PDF in a folder and reports which pages match your regex
patterns — credit-card numbers via built-in Visa/Mastercard/AmEx/Discover presets
with Luhn validation, or anything else you define.

Built for scanning thousands of files:

- Originals are never read in place. PDFs are staged into a hidden, content-addressed
  cache (SHA-256), so duplicate files are OCR'd once and re-scans reuse prior work.
- Raw matched values never reach the CSV. Everything is masked (`************1111`)
  and HMAC-tokenized with a per-machine key.
- Two layers of parallelism (process-per-PDF, threads-per-page) with cooperative
  cancellation that still writes a partial CSV.

**Windows:** double-click `run.bat`. Full walkthrough, including how to build a
standalone `.exe`, is in **[WINDOWS.md](WINDOWS.md)**.

**macOS / Linux:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
brew install tesseract          # or: apt install tesseract-ocr
python regminer.py
```

`reg.py` is an earlier draft of the same app, kept for reference. `regminer.py` is
the current version.

## s3scan.py

A separate, unrelated command-line tool: streams objects out of an S3 bucket and
regex-matches them for AWS keys, card numbers, emails, SSNs, and private keys. It
has its own dependencies (`aiobotocore`, `uvloop`, `tqdm`, `tenacity`) that are not
in `requirements.txt`.
