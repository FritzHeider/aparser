#!/usr/bin/env python3
"""
S3 PDF Keyword Scanner — GUI + OCR pipeline, batch-oriented.

Scoring model:
  Each PDF's text is matched against the editable keyword list
  (case-insensitive, word-boundary aware).
  score = number of DISTINCT keywords found.
  If score >= KEEP_THRESHOLD (default 3), the PDF is a keeper:
    copied to the keep dir and written to findings.jsonl.
  Everything else is deleted from the batch temp dir.

Batch model:
  For each batch of up to N PDFs:
    1. download the batch into the temp workdir
    2. extract text (text-first) / OCR image-only pages
    3. score keywords; keep hits, delete the rest
    4. purge the batch dir, advance to the next batch

Requires:
  pip install httpx orjson pymupdf pytesseract Pillow
  brew install tesseract
"""

import asyncio
import html
import io
import json
import os
import random
import re
import shutil
import sys
import threading
import queue
import tempfile
import traceback
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote

import httpx
import orjson
import pymupdf
import pytesseract
from PIL import Image

import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext


# ==========================================================================
# Default keywords (editable in the GUI)
# ==========================================================================
DEFAULT_KEYWORDS: list[str] = [
    "credit card",
    "cardholder",
    "cvv",
    "ccv",
    "exp",
    "expiration",
    "card authorization",
    "billing address",
    "zip",
    "account number",
    "authorization form",
    "third party",
    "visa",
    "mastercard",
    "amex",
    "american express",
    "american exress",
    "card number",
]

KEEP_THRESHOLD = 3


def build_keyword_patterns(keywords: list[str]) -> list[tuple[str, re.Pattern]]:
    """Compile each keyword to a case-insensitive, word-boundary regex."""
    pats: list[tuple[str, re.Pattern]] = []
    for kw in keywords:
        kw = kw.strip()
        if not kw:
            continue
        parts = [re.escape(p) for p in kw.split()]
        body = r"\s+".join(parts)
        left = r"\b" if kw[0].isalnum() else ""
        right = r"\b" if kw[-1].isalnum() else ""
        try:
            pats.append((kw, re.compile(left + body + right, re.IGNORECASE)))
        except re.error:
            continue
    return pats


def score_text(text: str, patterns: list[tuple[str, re.Pattern]]) -> tuple[int, list[str]]:
    """Return (distinct_keyword_count, sorted_matched_keywords)."""
    if not text or not patterns:
        return 0, []
    matched: set[str] = set()
    for kw, pat in patterns:
        if kw in matched:
            continue
        if pat.search(text):
            matched.add(kw)
    return len(matched), sorted(matched)


# ==========================================================================
# Constants
# ==========================================================================
OCR_DPI = 300
OCR_LANG = "eng"
OCR_CONFIG = "--psm 6"
MAX_PDF_BYTES = 200 * 1024 * 1024
DEFAULT_BATCH = 300

WORKROOT = os.path.expanduser("~/s3cc-tmp")
MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024

RETRYABLE_EXC = (
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.ConnectError,
    httpx.ReadTimeout,
    httpx.WriteError,
    httpx.PoolTimeout,
)
HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=5.0)


# ==========================================================================
# PDF text extraction
# ==========================================================================
def ocr_page_pixmap(pix: "pymupdf.Pixmap") -> str:
    with io.BytesIO(pix.tobytes("png")) as data:
        with Image.open(data) as img:
            return pytesseract.image_to_string(img, lang=OCR_LANG, config=OCR_CONFIG)


def extract_text_from_pdf(path: str, ocr_pool: ThreadPoolExecutor,
                          log, should_stop, max_pending: int = 1) -> tuple[str, int, int]:
    """Extract text with at most max_pending rendered OCR jobs in flight."""
    if max_pending < 1:
        raise ValueError("max_pending must be at least 1")
        try:
            doc = pymupdf.open(path)
        except Exception as e:
            log(f"Failed to open PDF {path}: {e}")
            return "", 0, 0
        futures = deque()
    try:
        text_parts: list[str] = []
        ocred = 0

        def collect_oldest():
            idx, fut = futures.popleft()
            try:
                text_parts[idx] = fut.result()
            except Exception as e:
                log(f"OCR page failed: {e}")
                text_parts[idx] = ""

        for page in doc:
            if should_stop():
                break
            native = page.get_text("text")
            if native and native.strip():
                text_parts.append(native)
                continue
            # Apply backpressure before allocating another potentially large bitmap.
            while len(futures) >= max_pending:
                collect_oldest()
            if should_stop():
                break
            pix = page.get_pixmap(dpi=OCR_DPI)
            try:
                futures.append((len(text_parts), ocr_pool.submit(ocr_page_pixmap, pix)))
            finally:
                del pix
            text_parts.append("")
            ocred += 1
        while futures:
            collect_oldest()
        return "\n".join(text_parts), doc.page_count, ocred
    finally:
        # A render/text/submit error must not leave jobs overlapping the next PDF.
        try:
            for _, fut in futures:
                fut.cancel()
            if futures:
                wait([fut for _, fut in futures])
        finally:
            doc.close()


# ==========================================================================
# S3 helpers
# ==========================================================================
def url_for(bucket: str, region: str, key: str) -> str:
    encoded = quote(key, safe="/")
    if "." in bucket:
        return f"https://s3.{region}.amazonaws.com/{bucket}/{encoded}"
    return f"https://{bucket}.s3.{region}.amazonaws.com/{encoded}"


def _free_bytes(path: str) -> int:
    try:
        return shutil.disk_usage(path).free
    except Exception:
        return 0


async def discover_region(client: httpx.AsyncClient, bucket: str,
                          fallback: str, log) -> str:
    try:
        r = await client.head(url_for(bucket, "us-east-1", ""),
                              follow_redirects=False, timeout=10.0)
        region = r.headers.get("x-amz-bucket-region")
        if region:
            return region
        if r.status_code == 200:
            return "us-east-1"
        if r.status_code == 404:
            raise RuntimeError(f"bucket '{bucket}' not found (404)")
    except RuntimeError:
        raise
    except Exception:
        pass
    return fallback


async def list_pdfs(client: httpx.AsyncClient, bucket: str, region: str,
                    prefix: str = "", max_objects: int = 0,
                    should_stop=None) -> list[tuple[str, int]]:
    base = (f"https://s3.{region}.amazonaws.com/{bucket}" if "." in bucket
            else f"https://{bucket}.s3.{region}.amazonaws.com")
    out: list[tuple[str, int]] = []
    token = None
    while True:
        if should_stop and should_stop():
            break
        params = {"list-type": "2", "max-keys": "1000"}
        if prefix:
            params["prefix"] = prefix
        if token:
            params["continuation-token"] = token
        r = await client.get(base, params=params, timeout=HTTP_TIMEOUT)
        if r.status_code == 404:
            raise RuntimeError(f"bucket '{bucket}' not found (404)")
        r.raise_for_status()
        body = r.text
        keys = re.findall(r"<Key>(.*?)</Key>", body, flags=re.S)
        sizes = re.findall(r"<Size>(\d+)</Size>", body, flags=re.S)
        for k, s in zip(keys, sizes):
            k = html.unescape(k)
            if k.lower().endswith(".pdf"):
                out.append((k, int(s)))
                if max_objects and len(out) >= max_objects:
                    return out
        m = re.search(r"<NextContinuationToken>(.*?)</NextContinuationToken>",
                      body, flags=re.S)
        token = m.group(1) if m else None
        if not token:
            break
    return out


def _norm_prefix(prefix: str) -> str:
    p = prefix.strip().lstrip("/")
    if p and not p.endswith("/"):
        p += "/"
    return p


def apply_prefix(prefix: str, keys: list[str]) -> list[str]:
    p = _norm_prefix(prefix)
    if not p:
        return keys
    out: list[str] = []
    for k in keys:
        if k.startswith(p):
            out.append(k)
        else:
            out.append(p + k.lstrip("/"))
    seen: set[str] = set()
    dedup: list[str] = []
    for k in out:
        if k not in seen:
            seen.add(k)
            dedup.append(k)
    return dedup


async def head_one(client: httpx.AsyncClient, bucket: str, region: str,
                   key: str, sem: asyncio.Semaphore, log) -> Optional[int]:
    async with sem:
        try:
            r = await client.head(url_for(bucket, region, key),
                                  follow_redirects=True, timeout=30.0)
            if r.status_code == 200:
                return int(r.headers.get("content-length", "0") or 0)
            log(f"missing: {key} (HTTP {r.status_code})")
            return None
        except Exception as e:
            log(f"head {key} failed: {e}")
            return None


async def download_one(client: httpx.AsyncClient, bucket: str, region: str,
                       key: str, dest_dir: str, sem: asyncio.Semaphore,
                       log, stats: dict, retries: int = 3) -> Optional[str]:
    async with sem:
        url = url_for(bucket, region, key)
        for attempt in range(1, retries + 1):
            try:
                r = await client.get(url, follow_redirects=True)
                if r.status_code == 200:
                    path = os.path.join(dest_dir, key.replace("/", "_"))
                    with open(path, "wb") as f:
                        f.write(r.content)
                    stats[200] = stats.get(200, 0) + 1
                    return path
                if r.status_code in (500, 502, 503, 504) and attempt < retries:
                    ra = r.headers.get("Retry-After")
                    wait = (float(ra) if ra and ra.replace(".", "", 1).isdigit()
                            else (0.5 * 2 ** attempt) + random.random())
                    await asyncio.sleep(min(wait, 10.0))
                    continue
                stats[r.status_code] = stats.get(r.status_code, 0) + 1
                log(f"download {key} -> HTTP {r.status_code}")
                return None
            except RETRYABLE_EXC as e:
                if attempt < retries:
                    await asyncio.sleep((0.5 * 2 ** attempt) + random.random())
                    continue
                stats["error"] = stats.get("error", 0) + 1
                log(f"download {key} failed after {retries} tries: "
                    f"{type(e).__name__}: {e}")
                return None
            except Exception as e:
                stats["error"] = stats.get("error", 0) + 1
                log(f"download {key} failed: {type(e).__name__}: {e}")
                return None
        return None


# ==========================================================================
# Config / result
# ==========================================================================
@dataclass
class ScanConfig:
    bucket: str
    region: str = "us-east-1"
    prefix: str = ""
    keepdir: str = "./keepers"
    out_path: str = "findings.jsonl"
    download_concurrency: int = 4
    ocr_workers: int = max(1, (os.cpu_count() or 2) // 2)
    dry_run: bool = False
    manual_keys: Optional[list[str]] = None
    max_objects: int = 0
    min_free_bytes: int = MIN_FREE_BYTES
    batch_size: int = DEFAULT_BATCH
    threshold: int = KEEP_THRESHOLD
    keywords: list[str] = field(default_factory=lambda: list(DEFAULT_KEYWORDS))


@dataclass
class ScanResult:
    bucket: str = ""
    region: str = ""
    prefix: str = ""
    pdfs_listed: int = 0
    pdfs_downloaded: int = 0
    pdfs_processed: int = 0
    pages_total: int = 0
    pages_ocred: int = 0
    pdf_with_hits: int = 0
    keyword_hits: int = 0
    ocr_errors: int = 0
    download_errors: int = 0
    missing: int = 0
    batches: int = 0
    dl_by_status: dict = field(default_factory=dict)
    aborted_reason: str = ""
    kept: list = field(default_factory=list)
    hits: list = field(default_factory=list)


# ==========================================================================
# Batch processing
# ==========================================================================
async def _process_batch(client, cfg, patterns, batch_pairs, workdir, ocr_pool,
                         out, log, progress, should_stop, should_pause,
                         on_hit, res: ScanResult, global_done: int,
                         global_total: int):
    if not batch_pairs:
        return global_done

    batch_dir = tempfile.mkdtemp(prefix="batch-", dir=workdir)
    log(f"[batch] {len(batch_pairs)} PDFs -> {os.path.basename(batch_dir)}")

    sem = asyncio.Semaphore(cfg.download_concurrency)
    dl_stats: dict = {}
    dl_tasks = [
        asyncio.create_task(
            download_one(client, cfg.bucket, res.region, key, batch_dir,
                         sem, log, dl_stats))
        for key, size in batch_pairs
        if size == 0 or size <= MAX_PDF_BYTES
    ]
    local: list[tuple[str, str]] = []
    btotal = len(dl_tasks)
    bdone = 0
    try:
        for coro in asyncio.as_completed(dl_tasks):
            if should_stop():
                for t in dl_tasks:
                    t.cancel()
                await asyncio.gather(*dl_tasks, return_exceptions=True)
                res.aborted_reason = "stopped by user"
                break
            path = await coro
            bdone += 1
            if path:
                local.append((os.path.basename(path), path))
            progress(global_done + bdone, max(1, global_total))
            if bdone % 50 == 0 or bdone == btotal:
                log(f"[batch] downloaded {bdone}/{btotal} "
                    f"(200={dl_stats.get(200,0)} 404={dl_stats.get(404,0)} "
                    f"403={dl_stats.get(403,0)} err={dl_stats.get('error',0)})")
    except Exception as e:
        log(f"batch download error: {e}")

    res.pdfs_downloaded += len(local)
    for k, v in dl_stats.items():
        if k == 200:
            continue
        res.dl_by_status[k] = res.dl_by_status.get(k, 0) + v
        res.download_errors += v

    for key, path in local:
        if should_stop():
            res.aborted_reason = "stopped by user"
            break
        while should_pause() and not should_stop():
            await asyncio.sleep(0.1)
        try:
            text, pages, ocred = await asyncio.get_running_loop().run_in_executor(
                None, extract_text_from_pdf, path, ocr_pool, log, should_stop,
                cfg.ocr_workers)
        except Exception as e:
            res.ocr_errors += 1
            log(f"extract {key} failed: {e}")
            continue
        res.pdfs_processed += 1
        res.pages_total += pages
        res.pages_ocred += ocred

        score, matched = score_text(text, patterns)
        if score >= cfg.threshold:
            res.pdf_with_hits += 1
            res.keyword_hits += score
            rec = {"bucket": cfg.bucket, "key": key, "pages": pages,
                   "ocred_pages": ocred, "score": score,
                   "keywords": matched}
            out.write(orjson.dumps(rec) + b"\n")
            out.flush()
            res.hits.append(rec)
            keep = os.path.join(cfg.keepdir, os.path.basename(path))
            try:
                shutil.copy2(path, keep)
                res.kept.append(keep)
            except Exception as e:
                log(f"keep copy failed for {key}: {e}")
            on_hit(rec)

    try:
        shutil.rmtree(batch_dir, ignore_errors=True)
    except Exception as e:
        log(f"batch purge failed: {e}")
    log(f"[batch] done; temp cleared")
    res.batches += 1
    return global_done + btotal


async def run_scan(cfg: ScanConfig, log, progress, should_stop,
                   should_pause, on_hit) -> ScanResult:
    res = ScanResult(bucket=cfg.bucket, prefix=cfg.prefix)
    os.makedirs(cfg.keepdir, exist_ok=True)
    os.makedirs(WORKROOT, exist_ok=True)
    workroot = tempfile.mkdtemp(prefix="s3cc-", dir=WORKROOT)
    patterns = build_keyword_patterns(cfg.keywords)
    log(f"workroot: {workroot} (batch_size={cfg.batch_size}, "
        f"threshold={cfg.threshold}, keywords={len(patterns)})")

    if not patterns:
        res.aborted_reason = "no keywords configured"
        log(f"ABORT: {res.aborted_reason}")
        return res

    if _free_bytes(WORKROOT) < cfg.min_free_bytes:
        res.aborted_reason = (
            f"only {_free_bytes(WORKROOT) // (1024*1024)} MiB free under "
            f"{WORKROOT}; need {cfg.min_free_bytes // (1024*1024)} MiB")
        log(f"ABORT: {res.aborted_reason}")
        return res

    if cfg.manual_keys is not None:
        keys = apply_prefix(cfg.prefix, cfg.manual_keys)
        log(f"mode: manual keys ({len(keys)} after prefix '{cfg.prefix}')")
    else:
        keys = None
        log(f"mode: bucket list (prefix '{cfg.prefix or '(none)'}', "
            f"max_objects={cfg.max_objects or 'unlimited'})")

    limits = httpx.Limits(max_connections=cfg.download_concurrency * 2,
                          max_keepalive_connections=cfg.download_concurrency)
    try:
        async with httpx.AsyncClient(limits=limits, timeout=HTTP_TIMEOUT,
                                     headers={"User-Agent": "s3-kw-ocr/1.1"}) as client:
            try:
                region = await discover_region(client, cfg.bucket, cfg.region, log)
            except RuntimeError as e:
                res.aborted_reason = str(e)
                log(f"ABORT: {e}")
                return res
            res.region = region
            log(f"[{cfg.bucket}] region -> {region}")

            if keys is not None:
                sem = asyncio.Semaphore(cfg.download_concurrency)
                log(f"HEAD-checking {len(keys)} keys…")
                heads = await asyncio.gather(
                    *(head_one(client, cfg.bucket, region, k, sem, log) for k in keys),
                    return_exceptions=True)
                pairs = [(k, sz) for k, sz in zip(keys, heads)
                         if isinstance(sz, int)]
                res.missing = len(keys) - len(pairs)
                if res.missing:
                    log(f"missing {res.missing} of {len(keys)} manual keys")
            else:
                try:
                    pairs = await list_pdfs(client, cfg.bucket, region,
                                            cfg.prefix, cfg.max_objects, should_stop)
                except RuntimeError as e:
                    res.aborted_reason = str(e)
                    log(f"ABORT: {e}")
                    return res
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 403:
                        log("ListBucket denied (403). Switch to the Manual keys tab.")
                    raise
            res.pdfs_listed = len(pairs)
            log(f"[{cfg.bucket}] {len(pairs)} PDFs to process in "
                f"{(len(pairs) + cfg.batch_size - 1) // cfg.batch_size} batches")
            progress(0, max(1, len(pairs)))

            if cfg.dry_run:
                for key, size in pairs:
                    log(f"  would scan: {key} ({size} bytes)")
                return res

            if should_stop():
                return res

            ocr_pool = ThreadPoolExecutor(max_workers=cfg.ocr_workers)
            out = open(cfg.out_path, "wb")
            try:
                global_total = len(pairs)
                global_done = 0
                i = 0
                while i < len(pairs):
                    if should_stop() or res.aborted_reason:
                        break
                    if _free_bytes(WORKROOT) < cfg.min_free_bytes:
                        res.aborted_reason = "low disk space; aborting"
                        log(f"ABORT: {res.aborted_reason}")
                        break
                    batch = pairs[i:i + cfg.batch_size]
                    i += cfg.batch_size
                    global_done = await _process_batch(
                        client, cfg, patterns, batch, workroot, ocr_pool, out,
                        log, progress, should_stop, should_pause, on_hit, res,
                        global_done, global_total)
                    log(f"[batch] progress {min(i, len(pairs))}/{len(pairs)} "
                        f"keepers={res.pdf_with_hits}")
            finally:
                out.close()
                ocr_pool.shutdown(wait=True, cancel_futures=True)
    finally:
        shutil.rmtree(workroot, ignore_errors=True)
    return res


# ==========================================================================
# GUI
# ==========================================================================
class KeywordDialog(tk.Toplevel):
    """Editable keyword list with Rebuild / Save / Load."""
    def __init__(self, parent, keywords: list[str], on_apply):
        super().__init__(parent)
        self.title("Edit keywords")
        self.geometry("520x560")
        self.transient(parent)
        self.grab_set()
        self.on_apply = on_apply

        ttk.Label(self, text="One keyword per line. Matching is case-insensitive; "
                             "word boundaries are applied to alphabetic ends.",
                  wraplength=480, justify="left").pack(anchor="w", padx=8, pady=(8, 4))

        self.text = scrolledtext.ScrolledText(self, height=20, wrap=tk.NONE)
        self.text.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)
        self.text.insert("1.0", "\n".join(keywords))

        bar = ttk.Frame(self, padding=8)
        bar.pack(fill=tk.X)
        ttk.Button(bar, text="Save to file…", command=self._save).pack(side=tk.LEFT)
        ttk.Button(bar, text="Load from file…", command=self._load).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(bar, text="Reset defaults", command=self._reset).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(bar, text="Cancel", command=self.destroy).pack(side=tk.RIGHT)
        ttk.Button(bar, text="Apply", command=self._apply).pack(side=tk.RIGHT, padx=(0, 6))

        self.count_lbl = ttk.Label(self, text="", padding=(8, 0, 8, 8))
        self.count_lbl.pack(anchor="w")
        self.text.bind("<KeyRelease>", lambda _e: self._update_count())
        self._update_count()

    def _keywords(self) -> list[str]:
        raw = self.text.get("1.0", tk.END)
        out: list[str] = []
        seen: set[str] = set()
        for line in raw.splitlines():
            k = line.strip()
            if not k or k in seen:
                continue
            seen.add(k)
            out.append(k)
        return out

    def _update_count(self):
        kws = self._keywords()
        try:
            pats = build_keyword_patterns(kws)
            self.count_lbl.configure(text=f"{len(kws)} keywords, "
                                          f"{len(pats)} valid patterns")
        except Exception as e:
            self.count_lbl.configure(text=f"error: {e}")

    def _apply(self):
        kws = self._keywords()
        if not kws:
            messagebox.showerror("No keywords", "Enter at least one keyword.")
            return
        pats = build_keyword_patterns(kws)
        if not pats:
            messagebox.showerror("No valid patterns",
                                 "None of the keywords compiled to a regex.")
            return
        self.on_apply(kws)
        self.destroy()

    def _save(self):
        f = filedialog.asksaveasfilename(defaultextension=".txt",
                                         initialfile="keywords.txt",
                                         filetypes=[("Text", "*.txt"), ("All", "*")])
        if not f:
            return
        try:
            with open(f, "w", encoding="utf-8") as fh:
                fh.write("\n".join(self._keywords()) + "\n")
            messagebox.showinfo("Saved", f"Saved {len(self._keywords())} keywords.")
        except Exception as e:
            messagebox.showerror("Save failed", str(e))

    def _load(self):
        f = filedialog.askopenfilename(filetypes=[("Text", "*.txt"), ("All", "*")])
        if not f:
            return
        try:
            with open(f, "r", encoding="utf-8") as fh:
                lines = [ln.strip() for ln in fh if ln.strip()]
        except Exception as e:
            messagebox.showerror("Load failed", str(e))
            return
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", "\n".join(lines))
        self._update_count()

    def _reset(self):
        self.text.delete("1.0", tk.END)
        self.text.insert("1.0", "\n".join(DEFAULT_KEYWORDS))
        self._update_count()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("S3 PDF Keyword Scanner")
        self.geometry("1300x880")
        self.minsize(1080, 720)

        self.log_queue: "queue.Queue[str]" = queue.Queue()
        self.hit_queue: "queue.Queue[dict]" = queue.Queue()
        self.progress_q: "queue.Queue[tuple[int,int]]" = queue.Queue()
        self.result_queue: "queue.Queue[tuple[str, object]]" = queue.Queue()

        self.worker_thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self.running = False

        self.keywords: list[str] = list(DEFAULT_KEYWORDS)

        self._build_ui()
        self._pump_queues()

    def _build_ui(self):
        top = ttk.Frame(self, padding=8)
        top.pack(side=tk.TOP, fill=tk.X)

        ttk.Label(top, text="Bucket:").grid(row=0, column=0, sticky="w")
        self.bucket_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.bucket_var, width=30).grid(
            row=0, column=1, sticky="w", padx=(4, 10))

        ttk.Label(top, text="Prefix:").grid(row=0, column=2, sticky="w")
        self.prefix_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.prefix_var, width=20).grid(
            row=0, column=3, sticky="w", padx=(4, 10))

        ttk.Label(top, text="Region:").grid(row=0, column=4, sticky="w")
        self.region_var = tk.StringVar(value="us-east-1")
        ttk.Entry(top, textvariable=self.region_var, width=12).grid(
            row=0, column=5, sticky="w", padx=(4, 10))

        ttk.Label(top, text="DL:").grid(row=0, column=6, sticky="w")
        self.conc_var = tk.IntVar(value=4)
        ttk.Spinbox(top, from_=1, to=64, textvariable=self.conc_var, width=5).grid(
            row=0, column=7, padx=(4, 10))

        ttk.Label(top, text="OCR:").grid(row=0, column=8, sticky="w")
        self.ocr_var = tk.IntVar(value=max(1, (os.cpu_count() or 2) // 2))
        ttk.Spinbox(top, from_=1, to=32, textvariable=self.ocr_var, width=5).grid(
            row=0, column=9, padx=(4, 10))

        ttk.Label(top, text="Max PDFs:").grid(row=0, column=10, sticky="w")
        self.max_var = tk.IntVar(value=0)
        ttk.Spinbox(top, from_=0, to=1000000, textvariable=self.max_var, width=8).grid(
            row=0, column=11, padx=(4, 10))

        ttk.Label(top, text="Batch:").grid(row=0, column=12, sticky="w")
        self.batch_var = tk.IntVar(value=DEFAULT_BATCH)
        ttk.Spinbox(top, from_=1, to=10000, textvariable=self.batch_var, width=7).grid(
            row=0, column=13, padx=(4, 10))

        ttk.Label(top, text="Threshold:").grid(row=0, column=14, sticky="w")
        self.thresh_var = tk.IntVar(value=KEEP_THRESHOLD)
        ttk.Spinbox(top, from_=1, to=50, textvariable=self.thresh_var,
                    width=4).grid(row=0, column=15, padx=(4, 10))

        self.dry_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Dry run", variable=self.dry_var).grid(
            row=0, column=16, padx=(0, 8))

        paths = ttk.Frame(self, padding=(8, 0, 8, 8))
        paths.pack(side=tk.TOP, fill=tk.X)
        ttk.Label(paths, text="Keep dir:").grid(row=0, column=0, sticky="w")
        self.keep_var = tk.StringVar(value=os.path.abspath("./keepers"))
        ttk.Entry(paths, textvariable=self.keep_var, width=44).grid(
            row=0, column=1, sticky="w", padx=(4, 4))
        ttk.Button(paths, text="…", width=3, command=self._pick_keepdir).grid(
            row=0, column=2, padx=(0, 12))
        ttk.Label(paths, text="Findings JSONL:").grid(row=0, column=3, sticky="w")
        self.out_var = tk.StringVar(value=os.path.abspath("findings.jsonl"))
        ttk.Entry(paths, textvariable=self.out_var, width=44).grid(
            row=0, column=4, sticky="w", padx=(4, 4))
        ttk.Button(paths, text="…", width=3, command=self._pick_outfile).grid(
            row=0, column=5)

        btns = ttk.Frame(self, padding=(8, 0, 8, 8))
        btns.pack(side=tk.TOP, fill=tk.X)
        self.start_btn = ttk.Button(btns, text="▶ Start scan", command=self._start)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.stop_btn = ttk.Button(btns, text="■ Stop", command=self._stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=(0, 6))
        self.pause_btn = ttk.Button(btns, text="⏸ Pause", command=self._toggle_pause,
                                    state=tk.DISABLED)
        self.pause_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="📂 Open keep dir",
                   command=lambda: self._open_path(self.keep_var.get())).pack(
            side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="📄 Open findings", command=self._open_findings).pack(
            side=tk.LEFT, padx=(0, 6))
        self.kw_btn = ttk.Button(btns, text="🔑 Keywords…", command=self._edit_keywords)
        self.kw_btn.pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="🧹 Clear log", command=self._clear_log).pack(
            side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="ℹ About", command=self._about).pack(side=tk.LEFT)

        prog = ttk.Frame(self, padding=(8, 0, 8, 8))
        prog.pack(side=tk.TOP, fill=tk.X)
        self.progress = ttk.Progressbar(prog, orient="horizontal", mode="determinate")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress_lbl = ttk.Label(prog, text="0 / 0", width=24, anchor="e")
        self.progress_lbl.pack(side=tk.LEFT, padx=(8, 0))

        nb = ttk.Notebook(self)
        nb.pack(side=tk.TOP, fill=tk.X, padx=8)

        t1 = ttk.Frame(nb, padding=6)
        ttk.Label(t1, text="List the bucket under the Prefix (blank = whole bucket). "
                           "Recurses into subfolders.").pack(anchor="w")
        ttk.Label(t1, text="If listing returns 403, switch to the Manual keys tab.",
                  foreground="#666").pack(anchor="w")
        nb.add(t1, text="Bucket scan (list)")

        t2 = ttk.Frame(nb, padding=6)
        ttk.Label(t2, text="Paste object keys, one per line. HTML entities are "
                           "unescaped automatically. Prefix is prepended to "
                           "relative keys.").pack(anchor="w")
        keybar = ttk.Frame(t2)
        keybar.pack(fill=tk.X, pady=(4, 4))
        ttk.Button(keybar, text="Load from file…", command=self._load_keys_file).pack(side=tk.LEFT)
        ttk.Button(keybar, text="Clear", command=self._clear_keys).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(keybar, text="Only .pdf", command=self._filter_pdf_keys).pack(
            side=tk.LEFT, padx=(6, 0))
        self.key_count = ttk.Label(keybar, text="0 keys")
        self.key_count.pack(side=tk.LEFT, padx=(12, 0))
        self.keys_text = scrolledtext.ScrolledText(t2, height=6, wrap=tk.NONE)
        self.keys_text.pack(fill=tk.X)
        self.keys_text.bind("<KeyRelease>", lambda _e: self._update_key_count())
        nb.add(t2, text="Manual keys")
        self.notebook = nb

        paned = ttk.Panedwindow(self, orient=tk.HORIZONTAL)
        paned.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=8, pady=8)

        left = ttk.Frame(paned)
        ttk.Label(left, text="Log").pack(anchor="w")
        self.log_view = scrolledtext.ScrolledText(left, height=18, wrap=tk.WORD,
                                                  state=tk.DISABLED)
        self.log_view.pack(fill=tk.BOTH, expand=True)
        paned.add(left, weight=3)

        right = ttk.Frame(paned)
        ttk.Label(right, text="Keepers (double-click to open kept file)").pack(anchor="w")
        cols = ("bucket", "key", "pages", "ocred", "score", "keywords")
        self.tree = ttk.Treeview(right, columns=cols, show="headings", height=12)
        for c, w in zip(cols, (100, 300, 50, 50, 55, 340)):
            self.tree.heading(c, text=c)
            self.tree.column(c, width=w, anchor="w")
        self.tree.pack(fill=tk.BOTH, expand=True)
        self.tree.bind("<Double-1>", self._open_hit)
        paned.add(right, weight=4)

        self.status_var = tk.StringVar(value="Idle")
        ttk.Label(self, textvariable=self.status_var, anchor="w", relief=tk.SUNKEN).pack(
            side=tk.BOTTOM, fill=tk.X)

    def _edit_keywords(self):
        def apply(kws: list[str]):
            self.keywords = kws
            try:
                pats = build_keyword_patterns(kws)
            except Exception:
                pats = []
            self.status_var.set(f"Keywords updated: {len(kws)} terms, "
                                f"{len(pats)} valid patterns")
        KeywordDialog(self, self.keywords, apply)

    def _update_key_count(self):
        self.key_count.configure(text=f"{len(self._parse_keys())} keys")

    def _parse_keys(self) -> list[str]:
        raw = self.keys_text.get("1.0", tk.END)
        out: list[str] = []
        seen: set[str] = set()
        for line in raw.splitlines():
            k = html.unescape(line.strip())
            if not k or k in seen:
                continue
            seen.add(k)
            out.append(k)
        return out

    def _load_keys_file(self):
        f = filedialog.askopenfilename(
            filetypes=[("Text/JSONL", "*.txt *.jsonl *.keys"), ("All", "*")])
        if not f:
            return
        try:
            with open(f, "r", encoding="utf-8") as fh:
                content = fh.read()
        except Exception as e:
            messagebox.showerror("Read failed", str(e))
            return
        lines: list[str] = []
        for line in content.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and "key" in obj:
                        lines.append(html.unescape(str(obj["key"])))
                        continue
                except Exception:
                    pass
            lines.append(html.unescape(line))
        self.keys_text.delete("1.0", tk.END)
        self.keys_text.insert("1.0", "\n".join(lines))
        self._update_key_count()

    def _clear_keys(self):
        self.keys_text.delete("1.0", tk.END)
        self._update_key_count()

    def _filter_pdf_keys(self):
        keys = [k for k in self._parse_keys() if k.lower().endswith(".pdf")]
        self.keys_text.delete("1.0", tk.END)
        self.keys_text.insert("1.0", "\n".join(keys))
        self._update_key_count()

    def _pick_keepdir(self):
        d = filedialog.askdirectory(initialdir=self.keep_var.get())
        if d:
            self.keep_var.set(d)

    def _pick_outfile(self):
        f = filedialog.asksaveasfilename(defaultextension=".jsonl",
                                         initialfile="findings.jsonl")
        if f:
            self.out_var.set(f)

    def _open_path(self, path: str):
        if not os.path.exists(path):
            messagebox.showinfo("Not found", f"Path does not exist:\n{path}")
            return
        if sys.platform == "darwin":
            if path.lower().endswith((".jsonl", ".json", ".txt", ".log")):
                if os.system(f'open -t "{path}"') != 0:
                    os.system(f'open -a TextEdit "{path}"')
            else:
                os.system(f'open "{path}"')
        elif os.name == "nt":
            os.startfile(path)  # type: ignore
        else:
            os.system(f'xdg-open "{path}"')

    def _open_findings(self):
        p = self.out_var.get()
        if os.path.exists(p):
            self._open_path(p)
        else:
            messagebox.showinfo("No findings yet", "Findings file does not exist yet.")

    def _clear_log(self):
        self.log_view.configure(state=tk.NORMAL)
        self.log_view.delete("1.0", tk.END)
        self.log_view.configure(state=tk.DISABLED)

    def _about(self):
        messagebox.showinfo(
            "About",
            "S3 PDF Keyword Scanner\n\n"
            "Scores each PDF by how many DISTINCT keywords appear "
            "(case-insensitive). Score >= threshold keeps the file.\n\n"
            "Use 🔑 Keywords… to edit the list, save/load it, or reset "
            "to defaults. Changes apply to the next Start.\n\n"
            "Batch model: download up to N PDFs, score, keep hits, delete rest.\n"
            "Scratch lives under ~/s3cc-tmp.\n"
            "Requires tesseract on PATH.",
        )

    def _open_hit(self, _evt):
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], "values")
        key = str(vals[1])
        candidate = os.path.join(self.keep_var.get(),
                                 os.path.basename(key.replace("/", "_")))
        if os.path.exists(candidate):
            self._open_path(candidate)
        else:
            messagebox.showinfo("Not kept", f"No kept file for {key}")

    def _toggle_pause(self):
        if not self.running:
            return
        if self.pause_event.is_set():
            self.pause_event.clear()
            self.pause_btn.configure(text="⏸ Pause")
            self.status_var.set("Running")
        else:
            self.pause_event.set()
            self.pause_btn.configure(text="▶ Resume")
            self.status_var.set("Paused")

    def _start(self):
        if self.running:
            return
        bucket = self.bucket_var.get().strip()
        if not bucket:
            messagebox.showerror("Bucket required", "Enter a bucket name.")
            return
        if shutil.which("tesseract") is None:
            messagebox.showerror("tesseract missing",
                                 "tesseract is not on PATH. Install it first.")
            return
        if not build_keyword_patterns(self.keywords):
            messagebox.showerror("No keywords",
                                 "Open 🔑 Keywords… and add at least one term.")
            return

        tab = self.notebook.index(self.notebook.select())
        manual: Optional[list[str]] = None
        if tab == 1:
            manual = self._parse_keys()
            if not manual:
                messagebox.showerror("No keys", "Paste object keys (one per line).")
                return

        self.running = True
        self.stop_event.clear()
        self.pause_event.clear()
        self.start_btn.configure(state=tk.DISABLED)
        self.stop_btn.configure(state=tk.NORMAL)
        self.pause_btn.configure(state=tk.NORMAL, text="⏸ Pause")
        self.status_var.set("Running")
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.progress["value"] = 0
        self.progress_lbl.configure(text="0 / 0")

        cfg = ScanConfig(
            bucket=bucket,
            region=self.region_var.get().strip() or "us-east-1",
            prefix=self.prefix_var.get().strip(),
            keepdir=self.keep_var.get(),
            out_path=self.out_var.get(),
            download_concurrency=max(1, int(self.conc_var.get())),
            ocr_workers=max(1, int(self.ocr_var.get())),
            dry_run=bool(self.dry_var.get()),
            manual_keys=manual,
            max_objects=max(0, int(self.max_var.get())),
            batch_size=max(1, int(self.batch_var.get())),
            threshold=max(1, int(self.thresh_var.get())),
            keywords=list(self.keywords),
        )
        self.worker_thread = threading.Thread(target=self._run_worker,
                                              args=(cfg,), daemon=True)
        self.worker_thread.start()

    def _stop(self):
        if not self.running:
            return
        self.stop_event.set()
        self.status_var.set("Stopping…")

    def _log(self, msg: str):
        self.log_queue.put(msg)

    def _progress(self, cur: int, total: int):
        self.progress_q.put((cur, total))

    def _should_stop(self) -> bool:
        return self.stop_event.is_set()

    def _should_pause(self) -> bool:
        return self.pause_event.is_set()

    def _on_hit(self, rec: dict):
        self.hit_queue.put(rec)

    def _run_worker(self, cfg: ScanConfig):
        try:
            res = asyncio.run(run_scan(cfg, self._log, self._progress,
                                       self._should_stop, self._should_pause,
                                       self._on_hit))
            self._log(
                f"summary: prefix='{res.prefix or '(none)'}' "
                f"listed={res.pdfs_listed} downloaded={res.pdfs_downloaded} "
                f"missing={res.missing} batches={res.batches} "
                f"dl={res.dl_by_status} processed={res.pdfs_processed} "
                f"keepers={res.pdf_with_hits} keyword_hits={res.keyword_hits} "
                f"ocr_errors={res.ocr_errors} pages={res.pages_total} "
                f"ocred_pages={res.pages_ocred}"
                + (f" aborted='{res.aborted_reason}'" if res.aborted_reason else ""))
            self.result_queue.put(("done", None))
        except Exception as e:
            tb = traceback.format_exc()
            self._log(f"FATAL: {e}\n{tb}")
            self.result_queue.put(("error", str(e)))

    def _pump_queues(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log_view.configure(state=tk.NORMAL)
                self.log_view.insert(tk.END, msg + "\n")
                self.log_view.see(tk.END)
                self.log_view.configure(state=tk.DISABLED)
        except queue.Empty:
            pass

        try:
            while True:
                cur, total = self.progress_q.get_nowait()
                self.progress["maximum"] = max(1, total)
                self.progress["value"] = cur
                self.progress_lbl.configure(text=f"{cur} / {total}")
        except queue.Empty:
            pass

        try:
            while True:
                rec = self.hit_queue.get_nowait()
                kws = ", ".join(rec["keywords"][:5]) + (
                    "…" if len(rec["keywords"]) > 5 else "")
                self.tree.insert("", tk.END, values=(
                    rec["bucket"], rec["key"], rec["pages"],
                    rec["ocred_pages"], rec["score"], kws,
                ))
        except queue.Empty:
            pass

        try:
            while True:
                kind, payload = self.result_queue.get_nowait()
                self.running = False
                self.start_btn.configure(state=tk.NORMAL)
                self.stop_btn.configure(state=tk.DISABLED)
                self.pause_btn.configure(state=tk.DISABLED, text="⏸ Pause")
                self.status_var.set("Done" if kind == "done" else f"Error: {payload}")
        except queue.Empty:
            pass

        self.after(100, self._pump_queues)


if __name__ == "__main__":
    if shutil.which("tesseract") is None:
        print("WARNING: tesseract not found on PATH — OCR will fail. "
              "Install with: brew install tesseract", file=sys.stderr)
    os.makedirs(WORKROOT, exist_ok=True)
    App().mainloop()