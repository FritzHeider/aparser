#!/usr/bin/env python3
"""
Async S3 sensitive-data scanner optimized for PDF content.

Fixes in this version:
  - StreamingBody is closed via `async with`, never `await body.close()`
    (aiobotocore's close() is synchronous; awaiting None raised TypeError).
  - ProcessPoolExecutor is created in main() before the event loop runs, so
    uvloop's signal polling no longer races pool startup.
  - KeyboardInterrupt exits cleanly with code 130 instead of a
    PyErr_CheckSignals traceback.
  - PDF extraction runs in the pool; pymupdf preferred, pypdf fallback.
  - Digit-run whitespace is collapsed so cards split across PDF line
    breaks still match.
  - Auto bucket-region discovery via HeadBucket.
  - Luhn, mod-97 IBAN, and DB-URL fake-host validators.
  - Scoped (?i:...) flags so patterns compose inside the combined regex.
  - Incremental JSONL output, flushed per finding.
"""

import asyncio
import io
import os
import re
import sys
import time
import logging
import argparse
import multiprocessing as mp
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from typing import Optional

import orjson
import uvloop
from aiobotocore.session import get_session
try:
    from aiobotocore.config import AioConfig
except ImportError:
    from botocore.config import Config as AioConfig
from tqdm.asyncio import tqdm
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from botocore.exceptions import ClientError

# ---- PDF backend selection (prefer pymupdf for speed) --------------------
_PDF_BACKEND: Optional[str] = None
_fitz = None
_PdfReader = None
try:
    import pymupdf as _fitz
    _PDF_BACKEND = "pymupdf"
except ImportError:
    try:
        import fitz as _fitz         # older pymupdf shim
        _PDF_BACKEND = "pymupdf"
    except ImportError:
        _fitz = None
if _PDF_BACKEND is None:
    try:
        from pypdf import PdfReader as _PdfReader
        _PDF_BACKEND = "pypdf"
    except ImportError:
        _PdfReader = None

asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())

logging.basicConfig(level=logging.ERROR, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)


# ==========================================================================
# Pattern definitions: (regex_bytes, category)
# ==========================================================================
_RAW_PATTERNS = {
    # ---- core ---------------------------------------------------------
    "AWS_KEY":          (rb"AKIA[0-9A-Z]{16}", "core"),
    # separators include \r\n\t so PDF-extracted line-wrapped cards match
    "CREDIT_CARD":      (rb"(?<!\d)(?:\d[ \t\r\n\-]?){12,18}\d(?![\d-])", "core"),
    "EMAIL":            (rb"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", "core"),
    "SSN":              (rb"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)", "core"),
    "PRIVATE_KEY":      (rb"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----", "core"),
    "GITHUB_TOKEN":     (rb"gh[pousr]_[A-Za-z0-9]{36,}", "core"),
    "SLACK_TOKEN":      (rb"xox[baprs]-[A-Za-z0-9-]{10,}", "core"),
    "JWT":              (rb"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}", "core"),
    "STRIPE_SECRET":    (rb"sk_(?:live|test)_[0-9A-Za-z]{24,}", "core"),
    "STRIPE_WEBHOOK":   (rb"whsec_[0-9A-Za-z]{32,}", "core"),
    "GCP_API_KEY":      (rb"AIza[0-9A-Za-z_\-]{35}", "core"),
    "SENDGRID_KEY":     (rb"SG\.[A-Za-z0-9_\-]{22}\.[A-Za-z0-9_\-]{43}", "core"),
    "MAILGUN_KEY":      (rb"key-[0-9a-zA-Z]{32}", "core"),
    "SLACK_WEBHOOK":    (rb"https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]+", "core"),
    "DISCORD_WEBHOOK":  (rb"https://discord(?:app)?\.com/api/webhooks/\d+/[\w-]+", "core"),
    "OPENAI_KEY":       (rb"sk-(?:proj-)?[A-Za-z0-9_\-]{32,}", "core"),
    "ANTHROPIC_KEY":    (rb"sk-ant-[A-Za-z0-9_\-]{20,}", "core"),
    "BASIC_AUTH":       (rb"(?i:authorization):\s*(?i:basic)\s+[A-Za-z0-9+/=]{16,}", "core"),
    "GCP_SERVICE_ACCT": (rb'"type":\s*"service_account"', "core"),
    "S3_PRESIGNED":     (rb"https://[^/\s]+\.s3[.-][^/\s]+\.amazonaws\.com/[^\s?]+\?[^\s]*X-Amz-Signature=[0-9a-f]{64}", "core"),

    # ---- secrets ------------------------------------------------------
    "DB_URL":           (rb"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp|mssql)://[^\s:@/]+:[^\s:@/]+@[^\s/\"']+", "secrets"),
    "AZURE_STORAGE":    (rb"DefaultEndpointsProtocol=https?;AccountName=[^;]+;AccountKey=[A-Za-z0-9+/=]{40,}", "secrets"),
    "AZURE_SAS":        (rb"\?sv=\d{4}-\d{2}-\d{2}&s[sco]=[^&\s]+&sig=[A-Za-z0-9%+/=]{20,}", "secrets"),
    "AZURE_CLIENT_SECRET": (rb"(?i:client)[_\-]?(?i:secret)\s*[:=]\s*[\"']?[A-Za-z0-9~._\-]{30,}", "secrets"),
    "TWILIO_SID":       (rb"AC[0-9a-f]{32}", "secrets"),
    "TWILIO_KEY":       (rb"SK[0-9a-f]{32}", "secrets"),
    "HEROKU_KEY":       (rb"heroku[a-z0-9]{32}", "secrets"),
    "NPM_TOKEN":        (rb"npm_[A-Za-z0-9]{36}", "secrets"),
    "PYPI_TOKEN":       (rb"pypi-AgEIcHlwaS5vcmc[A-Za-z0-9_\-]{50,}", "secrets"),
    "SHOPIFY_TOKEN":    (rb"shp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}", "secrets"),
    "MAILCHIMP_KEY":    (rb"[0-9a-f]{32}-us\d{1,2}", "secrets"),
    "DISCORD_TOKEN":    (rb"[MN][A-Za-z\d]{23}\.[\w-]{6}\.[\w-]{27}", "secrets"),
    "TELEGRAM_BOT":     (rb"\d{8,10}:AA[A-Za-z0-9_\-]{33}", "secrets"),
    "HUGGINGFACE":      (rb"hf_[A-Za-z0-9]{30,}", "secrets"),
    "CLOUDFLARE_TOKEN": (rb"(?i:(?:api|auth))[_\-]?(?i:(?:token|key))\s*[:=]\s*[\"']?[A-Za-z0-9_\-]{40}", "secrets"),
    "FIREBASE_URL":     (rb"https://[a-z0-9-]+\.firebaseio\.com", "secrets"),

    # ---- pii ----------------------------------------------------------
    "UK_NINO":          (rb"\b(?!BG|GB|NK|KN|TN|NT|ZZ)[ABCEGHJKLMNOPRSTWXYZ]{2}\d{6}[A-D]\b", "pii"),
    "UK_PHONE":         (rb"(?:\+44|0)7\d{3}[ -]?\d{6}\b", "pii"),
    "IBAN":             (rb"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b", "pii"),
    "CANADA_SIN":       (rb"\b\d{3}[- ]?\d{3}[- ]?\d{3}\b", "pii"),
}

SEVERITY = {
    "AWS_KEY": "critical", "PRIVATE_KEY": "critical", "GITHUB_TOKEN": "critical",
    "STRIPE_SECRET": "critical", "STRIPE_WEBHOOK": "critical",
    "GCP_API_KEY": "critical", "GCP_SERVICE_ACCT": "critical",
    "AZURE_STORAGE": "critical", "AZURE_SAS": "critical",
    "SENDGRID_KEY": "critical", "MAILGUN_KEY": "critical",
    "S3_PRESIGNED": "high", "JWT": "high", "SLACK_TOKEN": "high",
    "SLACK_WEBHOOK": "high", "DISCORD_WEBHOOK": "high", "DISCORD_TOKEN": "high",
    "OPENAI_KEY": "high", "ANTHROPIC_KEY": "high", "BASIC_AUTH": "high",
    "DB_URL": "high", "AZURE_CLIENT_SECRET": "high",
    "TWILIO_SID": "high", "TWILIO_KEY": "high", "HEROKU_KEY": "high",
    "NPM_TOKEN": "high", "PYPI_TOKEN": "high", "SHOPIFY_TOKEN": "high",
    "MAILCHIMP_KEY": "high", "TELEGRAM_BOT": "high", "HUGGINGFACE": "high",
    "CLOUDFLARE_TOKEN": "high",
    "CREDIT_CARD": "high", "SSN": "high", "IBAN": "high",
    "UK_NINO": "medium", "CANADA_SIN": "medium", "UK_PHONE": "low",
    "EMAIL": "low", "FIREBASE_URL": "low",
}

# PDFs are NOT skipped — they are extracted and scanned.
SKIP_PREFIXES = (
    "image/", "audio/", "video/", "font/", "application/zip",
    "application/gzip", "application/x-gzip", "application/x-tar",
    "application/x-7z-compressed", "application/x-rar-compressed",
    "application/octet-stream", "application/wasm",
    "application/vnd.ms-", "application/vnd.openxmlformats-",
)
SKIP_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".mp4", ".mov", ".mp3",
    ".zip", ".gz", ".tar", ".7z", ".rar", ".wasm",
    ".woff", ".woff2", ".ttf", ".otf", ".iso", ".bin", ".exe",
)

MAX_PDF_BYTES = 128 * 1024 * 1024
MAX_INMEM = 64 * 1024 * 1024
CHUNK = 4 * 1024 * 1024
TAIL = 512
MAX_HITS = 10
_DOUBLE = [0, 2, 4, 6, 8, 1, 3, 5, 7, 9]
_DB_FAKE_HOSTS = (b"localhost", b"127.0.0.1", b"example.com", b"example.org", b"0.0.0.0")
_SEVERITY_RANK = {"critical": 3, "high": 2, "medium": 1, "low": 0}

_DIGIT_RUN_WS = re.compile(rb"(?<=\d)[ \t\r\n]+(?=\d)")


# ==========================================================================
# Matcher state (per-process)
# ==========================================================================
_COMBINED: Optional[re.Pattern] = None
_NAME_BY_GROUP: Optional[dict] = None
_SEEDS: Optional[tuple] = None


def _install_matcher(combined, name_by_group, seeds):
    global _COMBINED, _NAME_BY_GROUP, _SEEDS
    _COMBINED, _NAME_BY_GROUP, _SEEDS = combined, name_by_group, seeds


def _init_worker(combined, name_by_group, seeds):
    _install_matcher(combined, name_by_group, seeds)


def build_matcher(groups: set[str]):
    patterns = {n: re.compile(p) for n, (p, cat) in _RAW_PATTERNS.items() if cat in groups}
    if not patterns:
        raise SystemExit(f"no patterns selected for {groups}")
    names = list(patterns)
    combined = re.compile(b"|".join(
        b"(?P<g%d>%s)" % (i, patterns[n].pattern) for i, n in enumerate(names)))
    name_by_group = {f"g{i}": n for i, n in enumerate(names)}
    seeds = set()
    for n in names:
        pat = patterns[n].pattern
        m = re.match(rb"([A-Za-z0-9_\-]{3,})", pat)
        if m:
            seeds.add(m.group(1))
    seeds = tuple(sorted(s for s in seeds if len(s) >= 2))
    return combined, name_by_group, seeds, patterns


# ==========================================================================
# Validators
# ==========================================================================
def _luhn_bytes(cand: bytes) -> bool:
    digits = bytes(c for c in cand if 48 <= c <= 57)
    if not (13 <= len(digits) <= 19):
        return False
    s, alt = 0, False
    for c in reversed(digits):
        n = c - 48
        s += _DOUBLE[n] if alt else n
        alt = not alt
    return s % 10 == 0


def _iban_ok(s: bytes) -> bool:
    t = s.replace(b" ", b"").decode("ascii", "ignore")
    if not (15 <= len(t) <= 34):
        return False
    rearranged = t[4:] + t[:4]
    try:
        digits = "".join(str(int(c, 36)) for c in rearranged if c.isalnum())
        return int(digits) % 97 == 1
    except ValueError:
        return False


def _db_ok(val: bytes) -> bool:
    host = val.split(b"@", 1)[-1].split(b"/", 1)[0].split(b":", 1)[0]
    return host not in _DB_FAKE_HOSTS and b"<" not in val


# ==========================================================================
# PDF extraction (module-level for process-pool pickling)
# ==========================================================================
def _extract_pdf_text(buf: bytes) -> tuple[bytes, str]:
    text_parts: list[str] = []
    try:
        if _PDF_BACKEND == "pymupdf":
            doc = _fitz.open(stream=buf, filetype="pdf")
            try:
                for page in doc:
                    text_parts.append(page.get_text("text"))
            finally:
                doc.close()
        elif _PDF_BACKEND == "pypdf":
            reader = _PdfReader(io.BytesIO(buf))
            for page in reader.pages:
                text_parts.append(page.extract_text() or "")
        else:
            return b"", "error:NoBackend"
    except Exception as e:
        return b"", f"error:{type(e).__name__}"
    raw = "\n".join(text_parts).encode("utf-8", "replace")
    return _DIGIT_RUN_WS.sub(b"", raw), _PDF_BACKEND


def _scan_pdf_bytes(buf: bytes) -> tuple[dict[str, list[str]], str]:
    text, backend = _extract_pdf_text(buf)
    if not text:
        return {}, backend
    return _scan_bytes(text), backend


# ==========================================================================
# Core matching
# ==========================================================================
def _scan_bytes(buf: bytes) -> dict[str, list[str]]:
    if not any(s in buf for s in _SEEDS):
        return {}
    hits: dict[str, list[str]] = {}
    for m in _COMBINED.finditer(buf):
        name = _NAME_BY_GROUP[m.lastgroup]
        val = m.group()
        if name == "CREDIT_CARD":
            val = val.rstrip(b" -")
            if not _luhn_bytes(val):
                continue
        elif name == "IBAN":
            if not _iban_ok(val):
                continue
        elif name == "DB_URL":
            if not _db_ok(val):
                continue
        lst = hits.get(name)
        if lst is None:
            hits[name] = [val.decode("ascii", "replace")]
        elif len(lst) < MAX_HITS:
            lst.append(val.decode("ascii", "replace"))
    return hits


# ==========================================================================
# Retry
# ==========================================================================
def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        return code in {"SlowDown", "Throttling", "ThrottlingException",
                        "RequestTimeout", "InternalError", "ServiceUnavailable"}
    return isinstance(exc, (asyncio.TimeoutError, ConnectionError))


retryable = retry(
    reraise=True,
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=0.3, min=0.3, max=5),
    retry=retry_if_exception_type((ClientError, asyncio.TimeoutError, ConnectionError)),
)


# ==========================================================================
# Region discovery
# ==========================================================================
async def discover_bucket_region(session, bucket: str, fallback: str) -> str:
    async with session.create_client("s3", region_name="us-east-1",
                                     config=AioConfig(retries={"max_attempts": 0})) as client:
        try:
            await client.head_bucket(Bucket=bucket)
            return "us-east-1"
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code in ("301", "PermanentRedirect", "Redirect"):
                headers = e.response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
                region = headers.get("x-amz-bucket-region")
                if region:
                    return region
            elif code in ("403", "AccessDenied"):
                logger.error("HeadBucket denied for %s; using fallback %s", bucket, fallback)
                return fallback
            elif code in ("404", "NoSuchBucket"):
                logger.error("bucket %s does not exist", bucket)
                return fallback
            else:
                logger.error("HeadBucket %s failed (%s); using fallback %s", bucket, code, fallback)
                return fallback
        except Exception as e:
            logger.error("HeadBucket %s unexpected error (%s); using fallback %s",
                         bucket, type(e).__name__, fallback)
            return fallback
    return fallback


# ==========================================================================
# Scanner
# ==========================================================================
class Scanner:
    def __init__(self, concurrency: int, queue_size: int,
                 workers: Optional[int], out_path: str, append: bool,
                 scan_pdfs: bool, pool: Optional[ProcessPoolExecutor]):
        self.sem = asyncio.Semaphore(concurrency)
        self.queue_size = queue_size
        self.workers = workers or concurrency * 4
        self.session = get_session()
        self._findings_lock = asyncio.Lock()
        self.scan_pdfs = scan_pdfs
        self.pool = pool
        self.out_path = out_path
        self._out = open(out_path, ("ab" if append else "wb"))
        self.stats: Counter = Counter()
        self.err_seen: set[str] = set()

    async def _match_async(self, buf: bytes) -> dict[str, list[str]]:
        if self.pool is None:
            return _scan_bytes(buf)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.pool, _scan_bytes, buf)

    async def _match_pdf_async(self, buf: bytes) -> tuple[dict[str, list[str]], str]:
        if self.pool is None:
            return _scan_pdf_bytes(buf)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.pool, _scan_pdf_bytes, buf)

    def _emit(self, finding: dict):
        finding["severity"] = max(
            (SEVERITY.get(k, "low") for k in finding["matches"]),
            key=lambda s: _SEVERITY_RANK[s],
        )
        self._out.write(orjson.dumps(finding) + b"\n")
        self._out.flush()
        self.stats["findings"] += 1

    @retryable
    async def _get(self, client, bucket, key):
        return await client.get_object(Bucket=bucket, Key=key)

    async def _scan_streaming(self, client, bucket: str, key: str) -> dict[str, list[str]]:
        resp = await self._get(client, bucket, key)
        async with resp["Body"] as body:
            tail = b""
            acc: dict[str, list[str]] = {}
            while True:
                chunk = await body.read(CHUNK)
                if not chunk:
                    break
                buf = tail + chunk
                hits = _scan_bytes(buf)
                for k, v in hits.items():
                    if k not in acc:
                        acc[k] = v[:MAX_HITS]
                    elif len(acc[k]) < MAX_HITS:
                        acc[k].extend(v[: MAX_HITS - len(acc[k])])
                tail = buf[-TAIL:]
            return acc

    async def _scan_object(self, client, bucket: str, key: str,
                           ctype: Optional[str], size: int):
        is_pdf = (ctype == "application/pdf") or key.lower().endswith(".pdf")
        if is_pdf:
            if not self.scan_pdfs:
                self.stats["skipped_pdf"] += 1
                return
            if size > MAX_PDF_BYTES:
                self.stats["skipped_pdf_too_large"] += 1
                return
        else:
            if ctype and ctype.startswith(SKIP_PREFIXES):
                self.stats["skipped_type"] += 1
                return
            if key.lower().endswith(SKIP_SUFFIXES):
                self.stats["skipped_type"] += 1
                return

        async with self.sem:
            try:
                resp = await self._get(client, bucket, key)
                async with resp["Body"] as body:
                    buf = await body.read()

                if not buf:
                    return

                if is_pdf:
                    hits, backend = await self._match_pdf_async(buf)
                    self.stats[f"pdf_backend:{backend}"] += 1
                    if not backend.startswith("error"):
                        self.stats["pdf_scanned"] += 1
                elif size > MAX_INMEM:
                    hits = await self._scan_streaming(client, bucket, key)
                else:
                    hits = await self._match_async(buf)

                self.stats["scanned"] += 1
                if hits:
                    async with self._findings_lock:
                        self._emit({"bucket": bucket, "key": key,
                                    "content_type": ctype,
                                    "is_pdf": is_pdf, "matches": hits})
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code in {"NoSuchKey", "AccessDenied", "InvalidObjectState"}:
                    self.stats[f"skipped_err:{code}"] += 1
                    if code not in self.err_seen:
                        self.err_seen.add(code)
                        logger.error("skipping objects with %s (logging once)", code)
                    return
                raise

    async def _worker(self, client, queue: asyncio.Queue, pbar):
        while True:
            item = await queue.get()
            try:
                if item is None:
                    return
                await self._scan_object(client, *item)
            except Exception:
                logger.exception("worker error on %s", item)
                self.stats["worker_error"] += 1
            finally:
                pbar.update(1)
                queue.task_done()

    async def scan_bucket(self, bucket: str, region: str,
                          role_arn: Optional[str] = None) -> bool:
        cfg = AioConfig(max_pool_connections=self.workers * 2,
                        retries={"max_attempts": 0},
                        tcp_keepalive=True)
        if role_arn:
            client_cm = await _assume_role_client(self.session, role_arn, region, cfg)
        else:
            client_cm = self.session.create_client("s3", region_name=region, config=cfg)

        async with client_cm as client:
            queue: asyncio.Queue = asyncio.Queue(maxsize=self.queue_size)
            pbar = tqdm(total=None, unit="obj", desc=f"scan {bucket} ({region})")
            workers = [asyncio.create_task(self._worker(client, queue, pbar))
                       for _ in range(self.workers)]
            try:
                paginator = client.get_paginator("list_objects_v2")
                async for page in paginator.paginate(Bucket=bucket):
                    for obj in page.get("Contents", []):
                        await queue.put((bucket, obj["Key"],
                                         obj.get("ContentType"), obj.get("Size", 0)))
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                logger.error("list %s failed: %s", bucket, code)
                self.stats[f"bucket_err:{code}"] += 1
                return False
            finally:
                for _ in workers:
                    await queue.put(None)
                await queue.join()
                await asyncio.gather(*workers, return_exceptions=True)
                pbar.close()
            return True

    def close(self):
        try:
            self._out.close()
        finally:
            if self.pool:
                self.pool.shutdown(wait=False, cancel_futures=True)

    def summary(self) -> str:
        return "\n".join(f"{k}: {v}" for k, v in sorted(self.stats.items()))


# ==========================================================================
# Role assumption
# ==========================================================================
async def _assume_role_client(session, role_arn: str, region: str, cfg):
    sts = session.create_client("sts", region_name=region)
    async with sts as c:
        resp = await c.assume_role(
            RoleArn=role_arn,
            RoleSessionName=f"scanner-{int(time.time())}",
        )
    creds = resp["Credentials"]
    return session.create_client(
        "s3", region_name=region,
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
        config=cfg,
    )


# ==========================================================================
# Dry run
# ==========================================================================
async def _dry_run(session, region: str, bucket: str):
    async with session.create_client("s3", region_name=region) as client:
        by_suffix: Counter = Counter()
        by_type: Counter = Counter()
        total = 0
        pdfs = 0
        paginator = client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(Bucket=bucket):
            for obj in page.get("Contents", []):
                total += 1
                key = obj["Key"]
                ctype = obj.get("ContentType")
                if ctype:
                    by_type[ctype.split(";")[0]] += 1
                if (ctype == "application/pdf") or key.lower().endswith(".pdf"):
                    pdfs += 1
                lk = key.lower()
                for suf in SKIP_SUFFIXES:
                    if lk.endswith(suf):
                        by_suffix[suf] += 1
                        break
        print(f"== {bucket}: {total} objects ({pdfs} PDFs) ==")
        print("top content-types:")
        for t, n in by_type.most_common(10):
            print(f"  {n:>8}  {t}")
        print("would-skip by suffix:")
        for s, n in by_suffix.most_common():
            print(f"  {n:>8}  {s}")


# ==========================================================================
# CLI
# ==========================================================================
def _parse_groups(arg: str) -> set[str]:
    if arg == "all":
        return {"core", "secrets", "pii"}
    groups = {g.strip() for g in arg.split(",") if g.strip()}
    valid = {"core", "secrets", "pii"}
    bad = groups - valid
    if bad:
        raise SystemExit(f"unknown pattern group(s): {', '.join(sorted(bad))}")
    if not groups:
        raise SystemExit("no pattern groups selected")
    return groups


async def main():
    ap = argparse.ArgumentParser(
        description="Async S3 sensitive-data scanner optimized for PDF content.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    ap.add_argument("--region", default="us-east-1",
                    help="fallback region if HeadBucket cannot determine it")
    ap.add_argument("--bucket", action="append", required=True)
    ap.add_argument("--concurrency", type=int, default=64,
                    help="max in-flight S3 GETs")
    ap.add_argument("--workers", type=int, default=None,
                    help="consumer tasks (default: concurrency * 4)")
    ap.add_argument("--queue-size", type=int, default=2000)
    ap.add_argument("--cpu", action="store_true",
                    help="offload non-PDF regex matching to the process pool too")
    ap.add_argument("--no-pdf", action="store_true",
                    help="skip PDFs entirely (fast path)")
    ap.add_argument("--patterns", default="core",
                    help="comma-separated groups: core,secrets,pii, or 'all'")
    ap.add_argument("--role-arn", default=None)
    ap.add_argument("--out", default="findings.jsonl")
    ap.add_argument("--append", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--log-file", default=None)
    args = ap.parse_args()

    if args.log_file:
        fh = logging.FileHandler(args.log_file)
        fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        logger.addHandler(fh)

    groups = _parse_groups(args.patterns)
    combined, name_by_group, seeds, patterns = build_matcher(groups)
    _install_matcher(combined, name_by_group, seeds)

    logger.error("pattern groups: %s (%d patterns)", ",".join(sorted(groups)), len(patterns))
    if _PDF_BACKEND:
        logger.error("PDF backend: %s", _PDF_BACKEND)
    elif not args.no_pdf:
        logger.error("no PDF backend installed (pip install pymupdf or pypdf); PDFs will be skipped")
        args.no_pdf = True

    session = get_session()

    if args.dry_run:
        for b in args.bucket:
            resolved = await discover_bucket_region(session, b, args.region)
            await _dry_run(session, resolved, b)
        return

    # Create the pool before the event loop drives any I/O (uvloop + spawn safe).
    pool: Optional[ProcessPoolExecutor] = None
    if args.cpu or not args.no_pdf:
        pool = ProcessPoolExecutor(
            max_workers=os.cpu_count() or 1,
            initializer=_init_worker,
            initargs=(combined, name_by_group, seeds),
        )

    scanner = Scanner(args.concurrency, args.queue_size, args.workers,
                      args.out, args.append, scan_pdfs=not args.no_pdf, pool=pool)
    try:
        for b in args.bucket:
            resolved = await discover_bucket_region(session, b, args.region)
            print(f"[{b}] region → {resolved}")
            await scanner.scan_bucket(b, resolved, args.role_arn)
    finally:
        scanner.close()

    print(scanner.summary())
    print(f"-> {args.out}")


if __name__ == "__main__":
    mp.set_start_method("spawn", force=True)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        sys.exit(130)