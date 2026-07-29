# Running RegMiner on Windows

RegMiner is a desktop app that OCRs every page of every PDF in a folder and reports
which pages match your regex patterns (credit-card numbers, SSNs, anything you define).
It is built for Windows: the staging cache, Tesseract discovery, long-path handling,
DPI awareness, and worker-process priority are all Windows-aware out of the box.

**Short version:** install Python and Tesseract, then double-click `run.bat`.

---

## 1. Install (once)

### Python

Install **Python 3.13, 64-bit** from <https://www.python.org/downloads/>.

In the installer, check **"Add python.exe to PATH"** on the first screen.

Two warnings:

- **Do not** use the "Windows embeddable package" or the Microsoft Store Python.
  Both omit `tkinter`, and RegMiner is a `tkinter` app — it will not start.
- 3.12 also works. 3.14 probably works, but a brand-new Python release is the
  usual reason `pip install pymupdf` fails (no compiled wheel published yet).
  3.13 is the safe pick.

### Tesseract OCR

RegMiner does the OCR through Tesseract, which is a separate program. Open
PowerShell or Command Prompt and run **one** of:

```
winget install UB-Mannheim.TesseractOCR
```

```
choco install tesseract
```

You do **not** need to edit your PATH. RegMiner probes the standard install
locations directly — `C:\Program Files\Tesseract-OCR\`, `Program Files (x86)`,
Chocolatey shims, and per-user installs — and derives `TESSDATA_PREFIX` from
wherever it finds `tesseract.exe`.

### Python packages

Either let `run.bat` do it for you (recommended), or do it by hand:

```
py -3 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

---

## 2. Run

Double-click **`run.bat`**.

The first launch creates the virtual environment and installs the packages, which
takes a minute or two. Every launch after that goes straight to the app.

Equivalent by hand:

```
.venv\Scripts\python.exe winminer.py
```

A console window opens alongside the app. That is intentional — it is where a
crash message would appear. Ignore it in normal use; the app has its own status log.

> **`winminer.py` and `regminer.py` are the same program.** They are byte-identical
> copies, so either one works on Windows. Be aware that they are genuine duplicates
> rather than one file importing the other: if you ever edit one, the same edit has
> to be made to the other or they will drift apart.

---

## 3. Use

1. **Select source folder** — pick the folder holding your PDFs. Subfolders are
   included. Your original files are never opened in place; each PDF is first
   copied into a private staging cache (see below) and read only from there.

2. **Patterns** — click **Add CC presets** for the built-in Visa / Mastercard /
   AmEx / Discover patterns, which are additionally Luhn-checked so most false
   positives are dropped. **Add regex** defines your own pattern with a label and
   category; tick the PAN option if it should get card-number treatment.

3. **OCR Options**
   - **FAST MODE** — restricts OCR to digit-shaped output. Much faster, and better
     when you only care about card numbers. Turn it off if your patterns contain letters.
   - **DPI** — 100 to 400, default 200. Higher is slower but reads small or faint
     print more reliably. Raise this only if OCR is visibly missing digits.

4. **Run** — you are asked where to save the CSV. Pick anywhere you like.

5. Progress shows pages done, elapsed time, and an ETA. **Cancel** stops cleanly
   and still writes the rows found so far.

### What lands in the CSV

Columns: `filename`, `page_number`, `regex_label`, `category`, `masked_value`,
`last4`, `scheme`, `luhn_valid`, `stable_token`, `ocr_confidence`, `context_snippet`.

Raw matched values are never written. A card number becomes `************1111`,
plus a `stable_token` — an HMAC of the value — so you can tell whether the same
number appears in two files without the file recording the number itself. The key
lives next to the staging cache as `regminer_secret.key` and is per-machine, so
tokens are not comparable across machines.

One thing to be aware of: `context_snippet` includes roughly 50 characters of
surrounding page text on each side (capped at 240). The match itself is masked
inside the snippet, but the neighbouring document text is not. Treat the output
CSV as sensitive.

The file is written as UTF-8 with a BOM, so Excel opens it correctly by double-click.

### The staging cache

```
%LOCALAPPDATA%\RegMiner\staging
```

Marked hidden, and sharded as `ab\cd\<sha256>.pdf`. Files are addressed by content
hash, so duplicate PDFs — however they are named — are OCR'd once. Re-scanning a
folder reuses what is already staged.

The **File** menu has **Clean staging directory…** (deletes staged PDFs, keeps the
secret key) and **Open staging folder in Explorer**.

Staging uses a hard link when it can, which costs no extra disk space. On a network
share, or a FAT/exFAT drive, hard links are unavailable and it falls back to a real
copy — slower, and it consumes disk equal to your source folder. Budget for that
before scanning a large share.

---

## 4. Troubleshooting

**"Missing system binary: tesseract"**
Tesseract is not installed, or it went somewhere non-standard. Either reinstall it
to the default location, or add the folder containing `tesseract.exe` to your PATH
(RegMiner checks PATH first).

**"Missing PDF renderer" / `pip install pymupdf` fails**
Almost always a Python version with no PyMuPDF wheel yet. Install Python 3.13 and
rebuild the venv (delete the `.venv` folder and re-run `run.bat`). Alternatively,
uncomment the `pdf2image` line in `requirements.txt` and run `choco install poppler`
— RegMiner will fall back to that renderer automatically.

**`ModuleNotFoundError: No module named 'tkinter'`**
You are on the embeddable or Store build of Python. Reinstall from python.org.

**The GUI opens but a warning box lists missing dependencies**
That is by design — RegMiner refuses to start a scan half-broken. The box names the
exact `pip` or `winget` command to fix each item.

**It's slow**
Expected. Every page of every PDF gets rendered and OCR'd; there is no sampling.
Worker processes deliberately run at BELOW_NORMAL priority so your machine stays
usable, and they still get all idle CPU. Turn on FAST MODE and leave DPI at 200 for
the best throughput.

**Nothing gets staged / permission errors under AppData**
Antivirus or Windows "Controlled folder access" is blocking writes to
`%LOCALAPPDATA%\RegMiner`. Add that folder as an allowed location.

**Very deep source paths**
Handled — paths past the 260-character limit get the `\\?\` long-path prefix
automatically.

---

## 5. Optional: build a standalone .exe

For handing RegMiner to someone who has no Python at all.

```
.venv\Scripts\activate
pip install pyinstaller
pyinstaller regminer.spec
```

The result is `dist\RegMiner\RegMiner.exe` plus its supporting files. Ship the
**whole `dist\RegMiner` folder**, not just the .exe.

Three things to know:

1. **The build must be run on Windows.** PyInstaller does not cross-compile;
   a macOS or Linux checkout cannot produce a Windows executable.

2. **Tesseract is still a separate install.** The .exe finds it at runtime via the
   normal discovery paths, so whoever runs it still needs
   `winget install UB-Mannheim.TesseractOCR`. Bundling Tesseract inside the app
   folder would require code changes to teach the discovery logic about PyInstaller's
   extraction directory, and is not supported here.

3. **One-folder, not one-file, on purpose.** RegMiner spawns worker processes for
   OCR, and on Windows each worker re-launches the executable. A one-file build
   would re-extract the entire bundle for every worker.

For your first build, open `regminer.spec` and set `console=True`. That makes any
startup failure visible. Once a scan completes end to end, set it back to
`console=False` for the version you distribute.
