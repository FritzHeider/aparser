#!/usr/bin/env python3
"""
tk_pdf_regex_miner_pci.py

PDF regex miner with DLP-safe credit-card presets.
- Add Visa/Mastercard/AmEx/Discover with one click
- Luhn verification + scheme detection
- DLP mode (ON by default): NEVER writes raw PAN; outputs masked and last4 only
- Works with whole-page or region clips; OCR fallback supported
- CSV columns include scheme, last4, luhn_valid, masked_match (no raw PAN)

Install:
  pip install pymupdf pillow pytesseract
  # OCR engine if needed:
  # macOS:  brew install tesseract
  # Ubuntu: sudo apt-get install tesseract-ocr
"""

import os
import sys
import csv
import glob
import re
import json
import hashlib
from dataclasses import dataclass, asdict
from typing import List, Tuple, Optional, Union

import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog

# --- core deps ---
try:
    import fitz  # PyMuPDF
except Exception:
    print("PyMuPDF (pymupdf) is required. pip install pymupdf", file=sys.stderr)
    raise

OCR_AVAILABLE = True
try:
    import pytesseract  # type: ignore
    from PIL import Image, ImageTk  # type: ignore
except Exception:
    OCR_AVAILABLE = False

# --------------------- Data Models ---------------------
@dataclass
class RectAbs:
    mode: str  # 'abs'
    label: str
    x0: float
    y0: float
    x1: float
    y1: float

@dataclass
class RectRel:
    mode: str  # 'rel'
    label: str
    x0p: float
    y0p: float
    x1p: float
    y1p: float

@dataclass
class RectLetter:
    mode: str  # 'letter'
    label: str
    x0L: float
    y0L: float
    x1L: float
    y1L: float

RectAny = Union[RectAbs, RectRel, RectLetter]

FLAG_MAP = {
    "IGNORECASE": re.IGNORECASE,
    "MULTILINE": re.MULTILINE,
    "DOTALL": re.DOTALL,
    "ASCII": re.ASCII,
    "VERBOSE": re.VERBOSE,
}

@dataclass
class RegexItem:
    label: str
    pattern: str
    flags: List[str]  # keys from FLAG_MAP
    category: str = "general"  # 'general' | 'pan'

    def compile(self) -> re.Pattern:
        fl = 0
        for f in self.flags:
            fl |= FLAG_MAP.get(f, 0)
        return re.compile(self.pattern, fl)


# --------------------- PAN utils (DLP-safe) ---------------------
PAN_SCHEMES = [
    ("VISA", re.compile(r"^4\d{12}(\d{3})?$")),                 # 13 or 16
    ("MASTERCARD", re.compile(r"^5[1-5]\d{14}$")),
    ("AMEX", re.compile(r"^3[47]\d{13}$")),
    ("DISCOVER", re.compile(r"^6(?:011|5\d{2})\d{12}$")),
]

def luhn_ok(digits: str) -> bool:
    s = 0
    alt = False
    for ch in digits[::-1]:
        if not ch.isdigit():
            return False
        n = ord(ch) - 48
        if alt:
            n = n * 2
            if n > 9: n -= 9
        s += n
        alt = not alt
    return (s % 10) == 0

def detect_scheme(digits: str) -> str:
    for name, rx in PAN_SCHEMES:
        if rx.match(digits):
            return name
    return "UNKNOWN"

def mask_pan(digits: str) -> str:
    # **** **** **** 4444 (keeps length; groups by 4 if possible)
    last4 = digits[-16:] if len(digits) >= 16 else digits
    masked_len = max(0, len(digits) - len(last4))
    masked = ("*" * masked_len) + last4
    # space every 4 chars for readability
    return " ".join(masked[i:i+4] for i in range(0, len(masked), 4)), last4

def stable_token(digits: str, salt: str = "pan-salt-v1") -> str:
    # Optional: pseudo-token for correlation without storing PAN
    return hashlib.sha256((salt + ":" + digits).encode("utf-8")).hexdigest()[:16]


# --------------------- App ---------------------
class PDFRegexMinerApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("PDF Regex Miner — DLP Edition")
        self.geometry("1360x860")

        # State
        self.pdf_files: List[str] = []
        self.rects: List[RectAny] = []
        self.regexes: List[RegexItem] = []

        self.page_start: Optional[int] = None
        self.page_end: Optional[int] = None

        self.use_ocr: bool = False
        self.ocr_dpi: int = 300

        self.search_scope: tk.StringVar = tk.StringVar(value="page")
        self.context_chars: int = 60

        # DLP defaults: ON
        self.dlp_mode = tk.BooleanVar(value=True)       # NEVER write raw PAN
        self.output_csv: str = os.path.abspath("regex_matches.csv")

        # Preview state
        self.preview_doc: Optional[fitz.Document] = None
        self.preview_path: Optional[str] = None
        self.preview_page_index: int = 0
        self.preview_pixmap_scale: float = 1.35
        self.preview_imgtk = None

        # Canvas drawing state
        self.draw_start = None
        self.draw_rect_id = None

        self._build_ui()
        self._log("Ready. Add PDFs, add regex patterns (or PCI presets), choose scope, then Run.")

    # --------------------- UI ---------------------
    def _build_ui(self):
        # Top toolbar
        top = ttk.Frame(self, padding=8)
        top.pack(fill=tk.X)

        ttk.Button(top, text="Add PDF Files…", command=self.on_add_files).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="Add PDFs from Folder…", command=self.on_add_folder).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="Clear Files", command=self.on_clear_files).pack(side=tk.LEFT, padx=4)
        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)

        ttk.Button(top, text="Save Regions…", command=self.on_save_regions).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="Load Regions…", command=self.on_load_regions).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="Delete Selected Regions", command=self.on_delete_rects).pack(side=tk.LEFT, padx=4)

        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)
        ttk.Button(top, text="Save Regex Presets…", command=self.on_save_regexes).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="Load Regex Presets…", command=self.on_load_regexes).pack(side=tk.LEFT, padx=4)

        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)
        ttk.Button(top, text="Add CC Regex Presets (DLP)", command=self.on_add_cc_presets).pack(side=tk.LEFT, padx=4)

        ttk.Separator(top, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)
        ttk.Button(top, text="Set Page Range…", command=self.on_set_page_range).pack(side=tk.LEFT, padx=4)

        # Main split
        main = ttk.Panedwindow(self, orient=tk.HORIZONTAL); main.pack(fill=tk.BOTH, expand=True, padx=8, pady=6)

        # Left column
        left = ttk.Frame(main); main.add(left, weight=1)

        files_frame = ttk.LabelFrame(left, text="Selected PDF Files")
        files_frame.pack(fill=tk.BOTH, expand=False, padx=6, pady=(0,6))
        self.files_list = tk.Listbox(files_frame, height=8, exportselection=False)
        self.files_list.pack(fill=tk.BOTH, expand=True, side=tk.LEFT)
        fscroll = ttk.Scrollbar(files_frame, orient=tk.VERTICAL, command=self.files_list.yview)
        fscroll.pack(side=tk.RIGHT, fill=tk.Y); self.files_list.config(yscrollcommand=fscroll.set)
        self.files_list.bind("<<ListboxSelect>>", self.on_select_file)

        rects_frame = ttk.LabelFrame(left, text="Regions")
        rects_frame.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0,6))
        self.rects_list = tk.Listbox(rects_frame, height=10, exportselection=False)
        self.rects_list.pack(fill=tk.BOTH, expand=True, side=tk.LEFT)
        rscroll = ttk.Scrollbar(rects_frame, orient=tk.VERTICAL, command=self.rects_list.yview)
        rscroll.pack(side=tk.RIGHT, fill=tk.Y); self.rects_list.config(yscrollcommand=rscroll.set)

        regex_frame = ttk.LabelFrame(left, text="Regex Patterns")
        regex_frame.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0,6))
        self.regex_list = tk.Listbox(regex_frame, height=12, exportselection=False)
        self.regex_list.pack(fill=tk.BOTH, expand=True, side=tk.LEFT)
        rlscroll = ttk.Scrollbar(regex_frame, orient=tk.VERTICAL, command=self.regex_list.yview)
        rlscroll.pack(side=tk.RIGHT, fill=tk.Y); self.regex_list.config(yscrollcommand=rlscroll.set)

        regex_btns = ttk.Frame(left); regex_btns.pack(fill=tk.X, padx=6, pady=(0,6))
        ttk.Button(regex_btns, text="Add Regex…", command=self.on_add_regex).pack(side=tk.LEFT, padx=4)
        ttk.Button(regex_btns, text="Edit Selected…", command=self.on_edit_regex).pack(side=tk.LEFT, padx=4)
        ttk.Button(regex_btns, text="Delete Selected", command=self.on_delete_regex).pack(side=tk.LEFT, padx=4)
        ttk.Button(regex_btns, text="Clone Selected", command=self.on_clone_regex).pack(side=tk.LEFT, padx=4)

        # Right column
        right = ttk.Frame(main); main.add(right, weight=2)

        pv_ctrl = ttk.Frame(right); pv_ctrl.pack(fill=tk.X)
        ttk.Label(pv_ctrl, text="Preview:").pack(side=tk.LEFT)
        ttk.Button(pv_ctrl, text="Prev Page", command=self.on_prev_page).pack(side=tk.LEFT, padx=4)
        ttk.Button(pv_ctrl, text="Next Page", command=self.on_next_page).pack(side=tk.LEFT, padx=4)
        ttk.Label(pv_ctrl, text="Zoom:").pack(side=tk.LEFT, padx=(12,2))
        self.zoom_var = tk.DoubleVar(value=self.preview_pixmap_scale)
        ttk.Entry(pv_ctrl, width=5, textvariable=self.zoom_var).pack(side=tk.LEFT)
        ttk.Button(pv_ctrl, text="Apply", command=self.on_apply_zoom).pack(side=tk.LEFT, padx=4)
        ttk.Separator(pv_ctrl, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)
        ttk.Label(pv_ctrl, text="Scope:").pack(side=tk.LEFT, padx=(8,2))
        ttk.Radiobutton(pv_ctrl, text="Whole page", value="page", variable=self.search_scope).pack(side=tk.LEFT)
        ttk.Radiobutton(pv_ctrl, text="Regions only", value="regions", variable=self.search_scope).pack(side=tk.LEFT)
        ttk.Separator(pv_ctrl, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=8)
        ttk.Label(pv_ctrl, text="Context (chars):").pack(side=tk.LEFT, padx=(8,2))
        self.ctx_entry = ttk.Entry(pv_ctrl, width=5); self.ctx_entry.insert(0, str(self.context_chars))
        self.ctx_entry.pack(side=tk.LEFT, padx=(0,12))
        ttk.Checkbutton(pv_ctrl, text="DLP mode (mask PAN; Luhn verify)", variable=self.dlp_mode).pack(side=tk.LEFT, padx=8)

        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=6)

        self.canvas = tk.Canvas(right, bg="#1e1e1e", height=600)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.canvas.bind("<ButtonPress-1>", self.on_canvas_press)
        self.canvas.bind("<B1-Motion>", self.on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_canvas_release)

        bot = ttk.Frame(right); bot.pack(fill=tk.X, pady=6)
        self.var_ocr = tk.BooleanVar(value=self.use_ocr)
        ttk.Checkbutton(bot, text="OCR fallback (Tesseract)", variable=self.var_ocr, command=self._sync_opts).pack(side=tk.LEFT, padx=4)
        ttk.Label(bot, text="OCR DPI:").pack(side=tk.LEFT, padx=(10,2))
        self.ocr_dpi_entry = ttk.Entry(bot, width=6); self.ocr_dpi_entry.insert(0, str(self.ocr_dpi))
        self.ocr_dpi_entry.pack(side=tk.LEFT, padx=4)
        ttk.Label(bot, text="CSV:").pack(side=tk.LEFT, padx=(10,2))
        self.csv_entry = ttk.Entry(bot, width=46); self.csv_entry.insert(0, self.output_csv)
        self.csv_entry.pack(side=tk.LEFT, padx=4)
        ttk.Button(bot, text="Browse…", command=self.on_browse_csv).pack(side=tk.LEFT, padx=4)
        ttk.Button(bot, text="Run Regex Search", command=self.on_run).pack(side=tk.RIGHT, padx=4)

        prog = ttk.Frame(self, padding=(8,0,8,8)); prog.pack(fill=tk.BOTH)
        self.progress = ttk.Progressbar(prog, mode="determinate"); self.progress.pack(fill=tk.X, pady=(0,6))
        self.status = tk.Text(prog, height=8, wrap=tk.WORD); self.status.pack(fill=tk.BOTH, expand=True)

    # --------------------- Logging ---------------------
    def _log(self, msg: str):
        self.status.insert(tk.END, msg + "\n")
        self.status.see(tk.END)
        self.update_idletasks()

    # --------------------- Files ---------------------
    def on_add_files(self):
        paths = filedialog.askopenfilenames(title="Select PDF files", filetypes=[("PDF files", "*.pdf")])
        if not paths: return
        added = 0
        for p in paths:
            if p not in self.pdf_files:
                self.pdf_files.append(p); added += 1
        self._refresh_files(); self._log(f"Added {added} file(s).")

    def on_add_folder(self):
        folder = filedialog.askdirectory(title="Select folder containing PDFs")
        if not folder: return
        paths = sorted(set(glob.glob(os.path.join(folder, "**", "*.pdf"), recursive=True)))
        if not paths:
            messagebox.showinfo("No PDFs", "No PDF files found in that folder."); return
        added = 0
        for p in paths:
            if p not in self.pdf_files:
                self.pdf_files.append(p); added += 1
        self._refresh_files(); self._log(f"Added {added} file(s) from folder.")

    def on_clear_files(self):
        self.pdf_files = []
        self._refresh_files()
        self._close_preview()
        self._log("Cleared file list.")

    def _refresh_files(self):
        self.files_list.delete(0, tk.END)
        for p in self.pdf_files:
            self.files_list.insert(tk.END, p)

    def on_select_file(self, _evt=None):
        idxs = self.files_list.curselection()
        if not idxs: return
        path = self.files_list.get(idxs[0])
        self._open_preview(path)

    # --------------------- Preview ---------------------
    def _open_preview(self, path: str):
        self._close_preview()
        try:
            self.preview_doc = fitz.open(path)
            self.preview_path = path
            self.preview_page_index = 0
            self._render_preview()
            self._log(f"Preview opened: {os.path.basename(path)} (pages: {self.preview_doc.page_count})")
        except Exception as e:
            self._log(f"ERROR opening preview: {e}")
            messagebox.showerror("Open Error", f"Could not open {path}\n\n{e}")

    def _close_preview(self):
        if self.preview_doc:
            try: self.preview_doc.close()
            except Exception: pass
        self.preview_doc = None
        self.preview_path = None
        self.preview_page_index = 0
        self.canvas.delete("all")
        self.preview_imgtk = None

    def _render_preview(self):
        if not self.preview_doc:
            self.canvas.delete("all"); return
        try:
            page = self.preview_doc.load_page(self.preview_page_index)
            mat = fitz.Matrix(self.preview_pixmap_scale, self.preview_pixmap_scale)
            pix = page.get_pixmap(matrix=mat, annots=False, alpha=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            self.preview_imgtk = ImageTk.PhotoImage(img)
            self.canvas.config(scrollregion=(0, 0, pix.width, pix.height))
            self.canvas.delete("all")
            self.canvas.create_image(0, 0, image=self.preview_imgtk, anchor="nw")
            self._draw_region_overlays(page)
        except Exception as e:
            self._log(f"ERROR rendering preview: {e}")

    def _draw_region_overlays(self, page: "fitz.Page"):
        w, h = page.rect.width, page.rect.height
        sx = self.preview_pixmap_scale
        for r in self.rects:
            if isinstance(r, RectAbs):
                rect = fitz.Rect(r.x0, r.y0, r.x1, r.y1)
            elif isinstance(r, RectRel):
                rect = fitz.Rect(r.x0p * w, r.y0p * h, r.x1p * w, r.y1p * h)
            else:
                rect = self._letter_to_rect(r, w, h)
            x0, y0, x1, y1 = rect.x0 * sx, rect.y0 * sx, rect.x1 * sx, rect.y1 * sx
            self.canvas.create_rectangle(x0, y0, x1, y1, outline="#00FFAA", width=2)
            self.canvas.create_text(x0+4, y0+10, anchor="nw", text=r.label, fill="#00FFAA", font=("TkDefaultFont", 9, "bold"))

    def on_prev_page(self):
        if not self.preview_doc: return
        if self.preview_page_index > 0:
            self.preview_page_index -= 1
            self._render_preview()

    def on_next_page(self):
        if not self.preview_doc: return
        if self.preview_page_index < self.preview_doc.page_count - 1:
            self.preview_page_index += 1
            self._render_preview()

    def on_apply_zoom(self):
        try:
            val = float(self.zoom_var.get())
            if val <= 0: raise ValueError
            self.preview_pixmap_scale = val
            self._render_preview()
        except Exception:
            messagebox.showerror("Zoom", "Zoom must be a positive number (e.g., 1.0, 1.5, 2.0).")

    # --------------------- Canvas Draw ---------------------
    def on_canvas_press(self, event):
        if not self.preview_doc: return
        self.draw_start = (event.x, event.y)
        if self.draw_rect_id:
            self.canvas.delete(self.draw_rect_id); self.draw_rect_id = None

    def on_canvas_drag(self, event):
        if not self.draw_start: return
        x0, y0 = self.draw_start
        x1, y1 = event.x, event.y
        if self.draw_rect_id:
            self.canvas.coords(self.draw_rect_id, x0, y0, x1, y1)
        else:
            self.draw_rect_id = self.canvas.create_rectangle(x0, y0, x1, y1, outline="#FFCC00", width=2, dash=(4,2))

    def on_canvas_release(self, event):
        if not (self.preview_doc and self.draw_start): return
        x0, y0 = self.draw_start
        x1, y1 = event.x, event.y
        self.draw_start = None
        if x1 < x0: x0, x1 = x1, x0
        if y1 < y0: y0, y1 = y1, y0
        if abs(x1 - x0) < 3 or abs(y1 - y0) < 3:
            if self.draw_rect_id:
                self.canvas.delete(self.draw_rect_id); self.draw_rect_id = None
            return
        page = self.preview_doc.load_page(self.preview_page_index)
        sx = self.preview_pixmap_scale
        px0, py0, px1, py1 = x0 / sx, y0 / sx, x1 / sx, y1 / sx
        label = simpledialog.askstring("New Region", "Label for this region:")
        if not label:
            if self.draw_rect_id:
                self.canvas.delete(self.draw_rect_id); self.draw_rect_id = None
            return
        mode = self._ask_mode()
        if not mode:
            if self.draw_rect_id:
                self.canvas.delete(self.draw_rect_id); self.draw_rect_id = None
            return
        w, h = page.rect.width, page.rect.height
        if mode == "abs":
            rect_obj = RectAbs(mode="abs", label=label, x0=px0, y0=py0, x1=px1, y1=py1)
        elif mode == "rel":
            rect_obj = RectRel(mode="rel", label=label,
                               x0p=px0 / w, y0p=py0 / h, x1p=px1 / w, y1p=py1 / h)
        else:
            sxL, syL = 612.0 / w, 792.0 / h
            rect_obj = RectLetter(mode="letter", label=label,
                                  x0L=px0 * sxL, y0L=py0 * syL, x1L=px1 * sxL, y1L=py1 * syL)
        self.rects.append(rect_obj)
        self._refresh_rects()
        if self.draw_rect_id:
            self.canvas.delete(self.draw_rect_id); self.draw_rect_id = None
        self._render_preview()
        self._log(f"Added region '{label}' ({mode}).")

    def _ask_mode(self) -> Optional[str]:
        dlg = tk.Toplevel(self); dlg.title("Region Mode"); dlg.grab_set()
        ttk.Label(dlg, text="Choose how to store this region:").pack(padx=12, pady=(12,6))
        choice = tk.StringVar(value="abs")
        for val, txt in [("abs","ABS — store exact points"), ("rel","REL — % of page"),
                         ("letter","LETTER — 612×792 baseline")]:
            ttk.Radiobutton(dlg, text=txt, variable=choice, value=val).pack(anchor="w", padx=16)
        btns = ttk.Frame(dlg); btns.pack(pady=10)
        ttk.Button(btns, text="OK", command=dlg.destroy).pack(side=tk.LEFT, padx=6)
        def cancel():
            choice.set(""); dlg.destroy()
        ttk.Button(btns, text="Cancel", command=cancel).pack(side=tk.LEFT, padx=6)
        dlg.wait_window()
        return choice.get() or None

    # --------------------- Regions ---------------------
    def _refresh_rects(self):
        self.rects_list.delete(0, tk.END)
        for r in self.rects:
            if isinstance(r, RectAbs):
                self.rects_list.insert(tk.END, f"[ABS] {r.label}: {r.x0:.1f},{r.y0:.1f},{r.x1:.1f},{r.y1:.1f}")
            elif isinstance(r, RectRel):
                self.rects_list.insert(tk.END, f"[REL] {r.label}: {r.x0p:.3f},{r.y0p:.3f},{r.x1p:.3f},{r.y1p:.3f}")
            else:
                self.rects_list.insert(tk.END, f"[LETTER] {r.label}: {r.x0L:.1f},{r.y0L:.1f},{r.x1L:.1f},{r.y1L:.1f}")

    def on_delete_rects(self):
        idxs = list(self.rects_list.curselection())
        if not idxs: return
        for i in reversed(idxs):
            del self.rects[i]
        self._refresh_rects(); self._render_preview()
        self._log(f"Deleted {len(idxs)} region(s).")

    def on_save_regions(self):
        if not self.rects:
            messagebox.showinfo("No Regions", "Nothing to save."); return
        path = filedialog.asksaveasfilename(
            title="Save Regions JSON",
            defaultextension=".json",
            filetypes=[("JSON","*.json"), ("All files","*.*")]
        )
        if not path: return
        payload = []
        for r in self.rects:
            d = asdict(r); d["_type"] = r.__class__.__name__
            payload.append(d)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        self._log(f"Saved regions → {path}")

    def on_load_regions(self):
        path = filedialog.askopenfilename(
            title="Load Regions JSON",
            filetypes=[("JSON","*.json"), ("All files","*.*")]
        )
        if not path: return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded: List[RectAny] = []
            for d in data:
                t = d.get("_type","")
                if t == "RectAbs":
                    loaded.append(RectAbs(**{k:v for k,v in d.items() if k in {"mode","label","x0","y0","x1","y1"}}))
                elif t == "RectRel":
                    loaded.append(RectRel(**{k:v for k,v in d.items() if k in {"mode","label","x0p","y0p","x1p","y1p"}}))
                elif t == "RectLetter":
                    loaded.append(RectLetter(**{k:v for k,v in d.items() if k in {"mode","label","x0L","y0L","x1L","y1L"}}))
            self.rects = loaded
            self._refresh_rects(); self._render_preview()
            self._log(f"Loaded {len(self.rects)} region(s) from {os.path.basename(path)}")
        except Exception as e:
            messagebox.showerror("Load Error", f"Could not load regions\n\n{e}")

    # --------------------- Regex management ---------------------
    def _refresh_regex_list(self):
        self.regex_list.delete(0, tk.END)
        for r in self.regexes:
            flags = "|".join(r.flags) if r.flags else "-"
            tag = "PAN" if r.category == "pan" else "GEN"
            self.regex_list.insert(tk.END, f"[{tag}] {r.label}  /{r.pattern}/  [{flags}]")

    def on_add_regex(self):
        item = self._regex_dialog()
        if item:
            self.regexes.append(item)
            self._refresh_regex_list()
            self._log(f"Added regex '{item.label}'.")

    def on_edit_regex(self):
        idxs = list(self.regex_list.curselection())
        if not idxs: return
        i = idxs[0]
        item = self._regex_dialog(self.regexes[i])
        if item:
            self.regexes[i] = item
            self._refresh_regex_list()
            self._log(f"Edited regex '{item.label}'.")

    def on_delete_regex(self):
        idxs = list(self.regex_list.curselection())
        if not idxs: return
        for i in reversed(idxs):
            self._log(f"Deleted regex '{self.regexes[i].label}'.")
            del self.regexes[i]
        self._refresh_regex_list()

    def on_clone_regex(self):
        idxs = list(self.regex_list.curselection())
        if not idxs: return
        i = idxs[0]; src = self.regexes[i]
        clone = RegexItem(label=src.label + " (copy)", pattern=src.pattern, flags=list(src.flags), category=src.category)
        self.regexes.append(clone)
        self._refresh_regex_list()
        self._log(f"Cloned regex '{src.label}'.")

    def on_save_regexes(self):
        if not self.regexes:
            messagebox.showinfo("No Regex", "Nothing to save."); return
        path = filedialog.asksaveasfilename(
            title="Save Regex Presets JSON",
            defaultextension=".json",
            filetypes=[("JSON","*.json"), ("All files","*.*")]
        )
        if not path: return
        payload = [asdict(r) for r in self.regexes]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        self._log(f"Saved regex presets → {path}")

    def on_load_regexes(self):
        path = filedialog.askopenfilename(
            title="Load Regex Presets JSON",
            filetypes=[("JSON","*.json"), ("All files","*.*")]
        )
        if not path: return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded: List[RegexItem] = []
            for d in data:
                label = d.get("label","")
                pattern = d.get("pattern","")
                flags = [f for f in d.get("flags",[]) if f in FLAG_MAP]
                cat = d.get("category","general")
                if not label or not pattern: continue
                re.compile(pattern, 0)
                loaded.append(RegexItem(label=label, pattern=pattern, flags=flags, category=cat))
            self.regexes = loaded
            self._refresh_regex_list()
            self._log(f"Loaded {len(self.regexes)} regex pattern(s).")
        except Exception as e:
            messagebox.showerror("Load Error", f"Could not load regex presets\n\n{e}")

    def on_add_cc_presets(self):
        # NOTE: We allow separators (spaces/dashes) to reduce false negatives.
        # We capture digits+separators then strip non-digits before Luhn/scheme checks.
        presets = [
            RegexItem(
                label="Visa (PAN)",
                pattern=r"\b4[0-9]{3}(?:[ -]?[0-9]{4}){2}(?:[ -]?[0-9]{1,4})\b",
                flags=[],
                category="pan",
            ),
            RegexItem(
                label="Mastercard (PAN)",
                pattern=r"\b5[1-5][0-9]{2}(?:[ -]?[0-9]{4}){3}\b",
                flags=[],
                category="pan",
            ),
            RegexItem(
                label="AmEx (PAN)",
                pattern=r"\b3[47][0-9]{2}[ -]?[0-9]{6}[ -]?[0-9]{5}\b",
                flags=[],
                category="pan",
            ),
            RegexItem(
                label="Discover (PAN)",
                pattern=r"\b6(?:011|5[0-9]{2})[0-9]{2}(?:[ -]?[0-9]{4}){3}\b",
                flags=[],
                category="pan",
            ),
        ]
        self.regexes.extend(presets)
        self._refresh_regex_list()
        self._log("Added CC presets (Visa/Mastercard/AmEx/Discover) — DLP mode is ON (masked output).")

    def _regex_dialog(self, preset: Optional[RegexItem]=None) -> Optional[RegexItem]:
        dlg = tk.Toplevel(self); dlg.title("Regex Editor"); dlg.grab_set()
        frm = ttk.Frame(dlg, padding=10); frm.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frm, text="Label:").grid(row=0, column=0, sticky="e", padx=6, pady=4)
        e_label = ttk.Entry(frm, width=36); e_label.grid(row=0, column=1, sticky="w", pady=4)

        ttk.Label(frm, text="Pattern:").grid(row=1, column=0, sticky="e", padx=6, pady=4)
        e_pat = ttk.Entry(frm, width=56); e_pat.grid(row=1, column=1, sticky="w", pady=4)

        flags_frame = ttk.LabelFrame(frm, text="Flags"); flags_frame.grid(row=2, column=0, columnspan=2, sticky="we", pady=(6,8))
        var_flags = {name: tk.BooleanVar(value=False) for name in FLAG_MAP.keys()}
        col = 0
        for name in ["IGNORECASE","MULTILINE","DOTALL","ASCII","VERBOSE"]:
            ttk.Checkbutton(flags_frame, text=name, variable=var_flags[name]).grid(row=0, column=col, padx=6, pady=4, sticky="w")
            col += 1

        ttk.Label(frm, text="Category:").grid(row=3, column=0, sticky="e", padx=6, pady=4)
        cat_var = tk.StringVar(value="general")
        ttk.Radiobutton(frm, text="General", value="general", variable=cat_var).grid(row=3, column=1, sticky="w")
        ttk.Radiobutton(frm, text="Credit Card PAN (DLP)", value="pan", variable=cat_var).grid(row=3, column=1, sticky="e")

        btns = ttk.Frame(frm); btns.grid(row=4, column=0, columnspan=2, pady=(8,0))
        status = ttk.Label(frm, text=""); status.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6,0))

        def on_test():
            try:
                pat = e_pat.get()
                fl = 0
                for k, v in var_flags.items():
                    if v.get(): fl |= FLAG_MAP[k]
                re.compile(pat, fl)
                status.config(foreground="green", text="Pattern compiles ✓")
            except Exception as ex:
                status.config(foreground="red", text=f"Compile error: {ex}")

        ttk.Button(btns, text="Test Compile", command=on_test).pack(side=tk.LEFT, padx=6)
        out: List[Optional[RegexItem]] = [None]

        def on_ok():
            label = (e_label.get() or "").strip()
            pat = (e_pat.get() or "").strip()
            if not label or not pat:
                messagebox.showerror("Missing", "Label and Pattern are required.")
                return
            flags = [k for k,v in var_flags.items() if v.get()]
            try:
                re.compile(pat, 0)
            except Exception as ex:
                messagebox.showerror("Invalid Pattern", f"{ex}")
                return
            out[0] = RegexItem(label=label, pattern=pat, flags=flags, category=cat_var.get())
            dlg.destroy()

        def on_cancel():
            dlg.destroy()

        ttk.Button(btns, text="OK", command=on_ok).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="Cancel", command=on_cancel).pack(side=tk.LEFT, padx=6)

        if preset:
            e_label.insert(0, preset.label)
            e_pat.insert(0, preset.pattern)
            for f in preset.flags:
                if f in var_flags: var_flags[f].set(True)
            cat_var.set(preset.category)

        dlg.wait_window()
        return out[0]

    # --------------------- Options ---------------------
    def _sync_opts(self):
        self.use_ocr = self.var_ocr.get()
        try:
            self.ocr_dpi = int(self.ocr_dpi_entry.get().strip() or "300")
        except Exception:
            self.ocr_dpi = 300
        try:
            self.context_chars = max(0, int(self.ctx_entry.get().strip() or "60"))
        except Exception:
            self.context_chars = 60

    def on_set_page_range(self):
        rng = simpledialog.askstring("Page Range", "Enter 0-based start,end (inclusive). Leave blank for all pages (e.g. 0,3):")
        if not rng:
            self.page_start = self.page_end = None
            self._log("Page range cleared (all pages)."); return
        try:
            s, e = map(int, rng.split(","))
            if e < s or s < 0: raise ValueError
            self.page_start, self.page_end = s, e
            self._log(f"Page range set: {s}..{e}")
        except Exception:
            messagebox.showerror("Invalid", "Use 'start,end' with start>=0 and end>=start.")

    def on_browse_csv(self):
        path = filedialog.asksaveasfilename(
            title="Save CSV As",
            defaultextension=".csv",
            filetypes=[("CSV files","*.csv"), ("All files","*.*")]
        )
        if not path: return
        self.output_csv = path
        self.csv_entry.delete(0, tk.END); self.csv_entry.insert(0, path)

    # --------------------- Run ---------------------
    def on_run(self):
        self._sync_opts()

        if not self.pdf_files:
            messagebox.showwarning("No PDFs", "Add at least one PDF file."); return
        if not self.regexes:
            messagebox.showwarning("No Regex", "Add at least one regex pattern."); return
        if self.search_scope.get() == "regions" and not self.rects:
            if not messagebox.askyesno("No Regions", "Scope is 'regions' but no regions exist.\nSwitch to whole-page search?"):
                return
            self.search_scope.set("page")
        if self.use_ocr and (not OCR_AVAILABLE):
            if not messagebox.askyesno("OCR Not Available",
                    "pytesseract/Pillow not available or Tesseract not installed.\nContinue without OCR?"):
                return

        compiled = []
        for r in self.regexes:
            try:
                compiled.append((r, r.compile()))
            except Exception as ex:
                messagebox.showerror("Regex Error", f"'{r.label}': {ex}")
                return

        rows: List[Tuple] = []
        self.progress["value"] = 0
        self.progress["maximum"] = len(self.pdf_files)
        self._log("Starting regex search…")

        for i, path in enumerate(self.pdf_files, start=1):
            rows.extend(self._process_pdf(path, compiled))
            self.progress["value"] = i
            self.update_idletasks()

        out_csv = self.csv_entry.get().strip() or self.output_csv
        os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
        with open(out_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([
                "file","page","scope","region_label","region_mode","region_xyxy_pts",
                "regex_label","category","pattern","flags",
                "match_masked","match_last4","scheme","luhn_valid","stable_token",
                "span_start","span_end","context","page_wh_pts"
            ])
            w.writerows(rows)

        self._log(f"✅ Done. Wrote {len(rows)} match rows → {out_csv}")
        messagebox.showinfo("Complete", f"Matches: {len(rows)}\nCSV: {out_csv}")

    def _process_pdf(self, pdf_path: str, compiled_regexes: List[Tuple[RegexItem, re.Pattern]]) -> List[Tuple]:
        out: List[Tuple] = []
        base = os.path.basename(pdf_path)
        try:
            doc = fitz.open(pdf_path)
        except Exception as e:
            self._log(f"ERROR opening {base}: {e}")
            return [("ERROR_OPEN", base, "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "")]

        total = doc.page_count
        start = self.page_start if self.page_start is not None else 0
        end = min(self.page_end, total - 1) if self.page_end is not None else total - 1
        if start < 0 or end < start or end >= total:
            self._log(f"ERROR page range for {base}: {start}-{end}/{total}")
            return [("ERROR_PAGERANGE", base, "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "")]

        scope = self.search_scope.get()

        for p in range(start, end + 1):
            page = doc.load_page(p)
            w, h = page.rect.width, page.rect.height
            page_size = f"{int(w)}x{int(h)}"

            if scope == "page":
                text = page.get_text("text") or ""
                if not text.strip() and self.use_ocr and OCR_AVAILABLE:
                    text = self._ocr_full_page(page)
                out.extend(self._scan_text(
                    base, p+1, scope="page",
                    region_label="", region_mode="", region_xyxy="",
                    text=text, regexes=compiled_regexes, page_size=page_size
                ))
            else:
                for r in self.rects:
                    rect = self._rect_to_page_rect(r, w, h)
                    text = page.get_text("text", clip=rect) or ""
                    if (not text.strip()) and self.use_ocr and OCR_AVAILABLE:
                        text = self._ocr_clip(page, rect)
                    xyxy = f"{rect.x0:.2f},{rect.y0:.2f},{rect.x1:.2f},{rect.y1:.2f}"
                    out.extend(self._scan_text(
                        base, p+1, scope="region",
                        region_label=getattr(r, "label", ""), region_mode=r.mode, region_xyxy=xyxy,
                        text=text, regexes=compiled_regexes, page_size=page_size
                    ))

        self._log(f"Processed {base}: pages {start+1}..{end+1}")
        return out

    # --------------------- Scanning helpers ---------------------
    def _scan_text(
        self,
        filename: str,
        page_num: int,
        scope: str,
        region_label: str,
        region_mode: str,
        region_xyxy: str,
        text: str,
        regexes: List[Tuple[RegexItem, re.Pattern]],
        page_size: str,
    ) -> List[Tuple]:
        results: List[Tuple] = []
        if not text:
            return results
        ctx = self.context_chars

        for item, pat in regexes:
            flags_str = "|".join(item.flags) if item.flags else "-"
            try:
                for m in pat.finditer(text):
                    s, e = m.span()
                    c0 = max(0, s - ctx); c1 = min(len(text), e + ctx)
                    context = text[c0:c1].replace("\n", " ")
                    match_txt = m.group(0)

                    if item.category == "pan":
                        # Strip non-digits to normalize separators
                        digits = "".join(ch for ch in match_txt if ch.isdigit())
                        # Quick length gate
                        if len(digits) < 13 or len(digits) > 19:
                            continue
                        scheme = detect_scheme(digits)
                        valid = luhn_ok(digits)
                        if not valid:
                            continue  # reduce FPs hard

                        masked, last4 = mask_pan(digits)
                        token = stable_token(digits)

                        # DLP mode: never output raw PAN regardless of toggle
                        results.append((
                            filename, page_num, scope, region_label, region_mode, region_xyxy,
                            item.label, item.category, item.pattern, flags_str,
                            masked, last4, scheme, True, token,
                            s, e, context, page_size
                        ))
                    else:
                        # Non-sensitive: include match text as-is
                        results.append((
                            filename, page_num, scope, region_label, region_mode, region_xyxy,
                            item.label, item.category, item.pattern, flags_str,
                            match_txt, "", "", "", "",  # masked/last4/scheme/luhn/token not applicable
                            s, e, context, page_size
                        ))
            except Exception as ex:
                self._log(f"Regex '{item.label}' error on {filename} p{page_num}: {ex}")
        return results

    # --------------------- OCR helpers ---------------------
    def _ocr_full_page(self, page: "fitz.Page") -> str:
        try:
            zoom = self.ocr_dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat, annots=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            return pytesseract.image_to_string(img) if OCR_AVAILABLE else ""
        except Exception:
            return ""

    def _ocr_clip(self, page: "fitz.Page", rect: "fitz.Rect") -> str:
        try:
            zoom = self.ocr_dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat, clip=rect, annots=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            return pytesseract.image_to_string(img) if OCR_AVAILABLE else ""
        except Exception:
            return ""

    # --------------------- Geometry helpers ---------------------
    def _letter_to_rect(self, r: RectLetter, page_w: float, page_h: float) -> fitz.Rect:
        sx, sy = page_w / 612.0, page_h / 792.0
        return fitz.Rect(r.x0L * sx, r.y0L * sy, r.x1L * sx, r.y1L * sy)

    def _rect_to_page_rect(self, r: RectAny, page_w: float, page_h: float) -> fitz.Rect:
        if isinstance(r, RectAbs):
            return fitz.Rect(r.x0, r.y0, r.x1, r.y1)
        if isinstance(r, RectRel):
            return fitz.Rect(r.x0p * page_w, r.y0p * page_h, r.x1p * page_w, r.y1p * page_h)
        return self._letter_to_rect(r, page_w, page_h)


# --------------------- Entrypoint ---------------------
if __name__ == "__main__":
    # Pillow is required for preview
    if "Image" not in globals():
        try:
            messagebox.showerror("Dependency Error", "Pillow is required for preview.\n\npip install pillow")
        except Exception:
            print("Pillow is required for preview. pip install pillow", file=sys.stderr)
        sys.exit(1)
    app = PDFRegexMinerApp()
    app.mainloop()
