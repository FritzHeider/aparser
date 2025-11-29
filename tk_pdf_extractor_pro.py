#!/usr/bin/env python3
"""
tk_pdf_extractor_pro.py

Tkinter GUI for extracting numbers from PDFs by regions you define.
Upgrades:
- Live PDF preview with page navigation
- Drag-to-draw rectangles on canvas
- Add region as ABS (points), REL (%), or LETTER autoscale (measured on 612x792)
- Save/Load region presets (JSON)
- Multi-file selection and folder import
- OCR fallback (optional), decimal normalization, page ranges
- CSV output with progress and logging

Install:
  pip install pymupdf pillow pytesseract
  # OCR engine (only if -- OCR fallback is enabled in UI)
  # macOS:  brew install tesseract
  # Ubuntu: sudo apt-get install tesseract-ocr
"""

import os
import sys
import csv
import glob
import re
import json
from dataclasses import dataclass, asdict
from typing import List, Tuple, Optional, Union

import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog

# --- core deps ---
try:
    import fitz  # PyMuPDF
except Exception as e:
    messagebox.showerror("Dependency Error", "PyMuPDF (pymupdf) is required.\n\npip install pymupdf")
    raise

OCR_AVAILABLE = True
try:
    import pytesseract  # type: ignore
    from PIL import Image, ImageTk  # type: ignore
except Exception:
    OCR_AVAILABLE = False
    # PIL is required for preview & OCR; if missing, we bail more gracefully later

NUMBER_RE = re.compile(r"-?\d+(?:[\.,]\d+)?")  # 123, -5, 1.23, 1,23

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

# --------------------- App ---------------------
class PDFExtractorApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("PDF Number Extractor — Pro")
        self.geometry("1200x780")

        # State
        self.pdf_files: List[str] = []
        self.rects: List[RectAny] = []
        self.page_start: Optional[int] = None
        self.page_end: Optional[int] = None
        self.use_ocr: bool = False
        self.ocr_dpi: int = 300
        self.normalize_decimal: bool = True
        self.output_csv: str = os.path.abspath("extracted_numbers.csv")

        # Preview state
        self.preview_doc: Optional[fitz.Document] = None
        self.preview_path: Optional[str] = None
        self.preview_page_index: int = 0
        self.preview_pixmap_scale: float = 1.5  # rendering scale for crisp view
        self.preview_imgtk = None

        # Canvas drawing state
        self.draw_start = None
        self.draw_rect_id = None

        self._build_ui()
        self._log("Ready. Add PDFs, draw regions on the preview, then Run.")

    # --------------------- UI Layout ---------------------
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

        ttk.Button(top, text="Set Page Range…", command=self.on_set_page_range).pack(side=tk.LEFT, padx=4)

        # Main split
        main = ttk.Panedwindow(self, orient=tk.HORIZONTAL)
        main.pack(fill=tk.BOTH, expand=True, padx=8, pady=6)

        # Left: files & regions
        left = ttk.Frame(main)
        main.add(left, weight=1)

        files_frame = ttk.LabelFrame(left, text="Selected PDF Files")
        files_frame.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0,6))

        self.files_list = tk.Listbox(files_frame, height=10, exportselection=False)
        self.files_list.pack(fill=tk.BOTH, expand=True, side=tk.LEFT)
        fscroll = ttk.Scrollbar(files_frame, orient=tk.VERTICAL, command=self.files_list.yview)
        fscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.files_list.config(yscrollcommand=fscroll.set)
        self.files_list.bind("<<ListboxSelect>>", self.on_select_file)

        rects_frame = ttk.LabelFrame(left, text="Regions")
        rects_frame.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0,6))

        self.rects_list = tk.Listbox(rects_frame, height=12, exportselection=False)
        self.rects_list.pack(fill=tk.BOTH, expand=True, side=tk.LEFT)
        rscroll = ttk.Scrollbar(rects_frame, orient=tk.VERTICAL, command=self.rects_list.yview)
        rscroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.rects_list.config(yscrollcommand=rscroll.set)

        # Right: preview + options + run
        right = ttk.Frame(main)
        main.add(right, weight=2)

        # Preview controls
        pv_ctrl = ttk.Frame(right)
        pv_ctrl.pack(fill=tk.X)

        ttk.Label(pv_ctrl, text="Preview:").pack(side=tk.LEFT)
        ttk.Button(pv_ctrl, text="Prev Page", command=self.on_prev_page).pack(side=tk.LEFT, padx=4)
        ttk.Button(pv_ctrl, text="Next Page", command=self.on_next_page).pack(side=tk.LEFT, padx=4)
        ttk.Label(pv_ctrl, text="Zoom:").pack(side=tk.LEFT, padx=(12,2))
        self.zoom_var = tk.DoubleVar(value=self.preview_pixmap_scale)
        zoom_entry = ttk.Entry(pv_ctrl, width=5, textvariable=self.zoom_var)
        zoom_entry.pack(side=tk.LEFT)
        ttk.Button(pv_ctrl, text="Apply", command=self.on_apply_zoom).pack(side=tk.LEFT, padx=4)

        ttk.Separator(right, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=6)

        # Canvas preview
        self.canvas = tk.Canvas(right, bg="#1e1e1e", height=600)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        # Mouse bindings for draw-to-select
        self.canvas.bind("<ButtonPress-1>", self.on_canvas_press)
        self.canvas.bind("<B1-Motion>", self.on_canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_canvas_release)

        # Options + Output + Run
        bot = ttk.Frame(right)
        bot.pack(fill=tk.X, pady=6)

        self.var_ocr = tk.BooleanVar(value=self.use_ocr)
        self.var_norm = tk.BooleanVar(value=self.normalize_decimal)

        ttk.Checkbutton(bot, text="OCR fallback (Tesseract)", variable=self.var_ocr, command=self._sync_opts).pack(side=tk.LEFT, padx=4)
        ttk.Label(bot, text="OCR DPI:").pack(side=tk.LEFT, padx=(10,2))
        self.ocr_dpi_entry = ttk.Entry(bot, width=6)
        self.ocr_dpi_entry.insert(0, str(self.ocr_dpi))
        self.ocr_dpi_entry.pack(side=tk.LEFT, padx=4)
        ttk.Checkbutton(bot, text="Normalize decimals", variable=self.var_norm, command=self._sync_opts).pack(side=tk.LEFT, padx=12)

        ttk.Label(bot, text="CSV:").pack(side=tk.LEFT, padx=(10,2))
        self.csv_entry = ttk.Entry(bot, width=40)
        self.csv_entry.insert(0, self.output_csv)
        self.csv_entry.pack(side=tk.LEFT, padx=4)
        ttk.Button(bot, text="Browse…", command=self.on_browse_csv).pack(side=tk.LEFT, padx=4)

        ttk.Button(bot, text="Run Extraction", command=self.on_run).pack(side=tk.RIGHT, padx=4)

        # Progress + log
        prog = ttk.Frame(self, padding=(8,0,8,8))
        prog.pack(fill=tk.BOTH)
        self.progress = ttk.Progressbar(prog, mode="determinate")
        self.progress.pack(fill=tk.X, pady=(0,6))
        self.status = tk.Text(prog, height=8, wrap=tk.WORD)
        self.status.pack(fill=tk.BOTH, expand=True)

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
                self.pdf_files.append(p)
                added += 1
        self._refresh_files()
        self._log(f"Added {added} file(s).")

    def on_add_folder(self):
        folder = filedialog.askdirectory(title="Select folder containing PDFs")
        if not folder: return
        paths = sorted(set(glob.glob(os.path.join(folder, "**", "*.pdf"), recursive=True)))
        if not paths:
            messagebox.showinfo("No PDFs", "No PDF files found in that folder.")
            return
        added = 0
        for p in paths:
            if p not in self.pdf_files:
                self.pdf_files.append(p); added += 1
        self._refresh_files()
        self._log(f"Added {added} file(s) from folder.")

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
            try:
                self.preview_doc.close()
            except Exception:
                pass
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
            # draw current regions that apply to this page (visualization only: we draw ABS and LETTER bounding boxes; REL scaled to page)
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
            # scale to screen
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
            self.canvas.delete(self.draw_rect_id)
            self.draw_rect_id = None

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

        # Normalize
        if x1 < x0: x0, x1 = x1, x0
        if y1 < y0: y0, y1 = y1, y0
        if abs(x1 - x0) < 3 or abs(y1 - y0) < 3:
            # too small; discard
            if self.draw_rect_id:
                self.canvas.delete(self.draw_rect_id)
                self.draw_rect_id = None
            return

        # Convert screen coords -> page coords (points)
        page = self.preview_doc.load_page(self.preview_page_index)
        sx = self.preview_pixmap_scale
        px0, py0, px1, py1 = x0 / sx, y0 / sx, x1 / sx, y1 / sx

        # Prompt: label + mode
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

        # Build region in chosen mode
        w, h = page.rect.width, page.rect.height
        if mode == "abs":
            rect_obj = RectAbs(mode="abs", label=label, x0=px0, y0=py0, x1=px1, y1=py1)
        elif mode == "rel":
            rect_obj = RectRel(mode="rel", label=label,
                               x0p=px0 / w, y0p=py0 / h, x1p=px1 / w, y1p=py1 / h)
        else:  # letter
            # map page coord back to letter baseline (612x792)
            sxL, syL = 612.0 / w, 792.0 / h
            rect_obj = RectLetter(mode="letter", label=label,
                                  x0L=px0 * sxL, y0L=py0 * syL, x1L=px1 * sxL, y1L=py1 * syL)

        self.rects.append(rect_obj)
        self._refresh_rects()
        # Keep drawn overlay as permanent visualization (convert to fixed teal)
        if self.draw_rect_id:
            self.canvas.delete(self.draw_rect_id)
            self.draw_rect_id = None
        self._render_preview()
        self._log(f"Added region '{label}' ({mode}).")

    def _ask_mode(self) -> Optional[str]:
        dlg = tk.Toplevel(self)
        dlg.title("Region Mode")
        dlg.grab_set()
        ttk.Label(dlg, text="Choose how to store this region:").pack(padx=12, pady=(12,6))
        choice = tk.StringVar(value="abs")
        for val, txt in [("abs","ABS — store exact points"), ("rel","REL — store as % of page"),
                         ("letter","LETTER — store on 612×792 baseline")]:
            ttk.Radiobutton(dlg, text=txt, variable=choice, value=val).pack(anchor="w", padx=16)
        btns = ttk.Frame(dlg); btns.pack(pady=10)
        def ok():
            dlg.destroy()
        def cancel():
            choice.set(""); dlg.destroy()
        ttk.Button(btns, text="OK", command=ok).pack(side=tk.LEFT, padx=6)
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
        self._refresh_rects()
        self._render_preview()
        self._log(f"Deleted {len(idxs)} region(s).")

    def on_save_regions(self):
        if not self.rects:
            messagebox.showinfo("No Regions", "Nothing to save.")
            return
        path = filedialog.asksaveasfilename(
            title="Save Regions JSON",
            defaultextension=".json",
            filetypes=[("JSON","*.json"), ("All files","*.*")]
        )
        if not path: return
        payload = []
        for r in self.rects:
            d = asdict(r)
            d["_type"] = r.__class__.__name__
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
            self._refresh_rects()
            self._render_preview()
            self._log(f"Loaded {len(self.rects)} region(s) from {os.path.basename(path)}")
        except Exception as e:
            messagebox.showerror("Load Error", f"Could not load regions\n\n{e}")

    # --------------------- Options ---------------------
    def _sync_opts(self):
        self.use_ocr = self.var_ocr.get()
        self.normalize_decimal = self.var_norm.get()

    def on_set_page_range(self):
        rng = simpledialog.askstring("Page Range", "Enter 0-based start,end (inclusive). Leave blank for all pages (e.g. 0,3):")
        if not rng:
            self.page_start = self.page_end = None
            self._log("Page range cleared (all pages).")
            return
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
        self.csv_entry.delete(0, tk.END)
        self.csv_entry.insert(0, path)

    # --------------------- Extraction ---------------------
    def on_run(self):
        # sync options
        self._sync_opts()
        try:
            self.ocr_dpi = int(self.ocr_dpi_entry.get().strip() or "300")
        except Exception:
            messagebox.showerror("Invalid OCR DPI", "OCR DPI must be an integer.")
            return

        if not self.pdf_files:
            messagebox.showwarning("No PDFs", "Add at least one PDF file.")
            return
        if not self.rects:
            messagebox.showwarning("No Regions", "Add at least one region.")
            return
        if self.use_ocr and (not OCR_AVAILABLE):
            if not messagebox.askyesno("OCR Not Available",
                    "pytesseract/Pillow not available or Tesseract not installed.\nContinue without OCR?"):
                return

        rows: List[Tuple] = []
        self.progress["value"] = 0
        self.progress["maximum"] = len(self.pdf_files)
        self._log("Starting extraction…")

        for i, path in enumerate(self.pdf_files, start=1):
            rows.extend(self._process_pdf(path))
            self.progress["value"] = i
            self.update_idletasks()

        # write CSV
        out_csv = self.csv_entry.get().strip() or self.output_csv
        os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
        with open(out_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["file","page","rect_label","mode","rect_xyxy_pts","numbers","raw_text_sample","page_wh_pts"])
            w.writerows(rows)

        self._log(f"✅ Done. Wrote {len(rows)} rows → {out_csv}")
        messagebox.showinfo("Complete", f"Rows: {len(rows)}\nCSV: {out_csv}")

    def _process_pdf(self, pdf_path: str) -> List[Tuple]:
        out: List[Tuple] = []
        base = os.path.basename(pdf_path)
        try:
            doc = fitz.open(pdf_path)
        except Exception as e:
            self._log(f"ERROR opening {base}: {e}")
            return [("ERROR_OPEN", base, "", "", "", "", "", "")]

        total = doc.page_count
        start = self.page_start if self.page_start is not None else 0
        end = min(self.page_end, total - 1) if self.page_end is not None else total - 1
        if start < 0 or end < start or end >= total:
            self._log(f"ERROR page range for {base}: {start}-{end}/{total}")
            return [("ERROR_PAGERANGE", base, "", "", "", "", "", "")]

        for p in range(start, end + 1):
            page = doc.load_page(p)
            w, h = page.rect.width, page.rect.height
            for r in self.rects:
                rect = self._rect_to_page_rect(r, w, h)
                text = page.get_text("text", clip=rect) or ""
                if not text.strip() and self.use_ocr and OCR_AVAILABLE:
                    text = self._ocr_clip(page, rect)

                numbers = self._parse_numbers(text)
                xyxy = f"{rect.x0:.2f},{rect.y0:.2f},{rect.x1:.2f},{rect.y1:.2f}"
                out.append((base, p+1, getattr(r, "label", ""), r.mode, xyxy,
                            ";".join(numbers), (text or "").strip().replace("\n"," ")[:1000],
                            f"{int(w)}x{int(h)}"))
        self._log(f"Processed {base}: pages {start+1}..{end+1}")
        return out

    # --------------------- Helpers ---------------------
    def _letter_to_rect(self, r: RectLetter, page_w: float, page_h: float) -> fitz.Rect:
        sx, sy = page_w / 612.0, page_h / 792.0
        return fitz.Rect(r.x0L * sx, r.y0L * sy, r.x1L * sx, r.y1L * sy)

    def _rect_to_page_rect(self, r: RectAny, page_w: float, page_h: float) -> fitz.Rect:
        if isinstance(r, RectAbs):
            return fitz.Rect(r.x0, r.y0, r.x1, r.y1)
        if isinstance(r, RectRel):
            return fitz.Rect(r.x0p * page_w, r.y0p * page_h, r.x1p * page_w, r.y1p * page_h)
        return self._letter_to_rect(r, page_w, page_h)

    def _parse_numbers(self, text: str) -> List[str]:
        nums = NUMBER_RE.findall(text or "")
        if self.var_norm.get():
            cleaned = []
            for n in nums:
                if "," in n and "." in n:
                    cleaned.append(n.replace(",", ""))   # thousand sep
                else:
                    cleaned.append(n.replace(",", ".")) # decimal comma -> dot
            return cleaned
        return nums

    def _ocr_clip(self, page: "fitz.Page", rect: "fitz.Rect") -> str:
        # Render just the clip at DPI for faster OCR
        try:
            zoom = self.ocr_dpi / 72.0
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat, clip=rect, annots=False)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            return pytesseract.image_to_string(img) if OCR_AVAILABLE else ""
        except Exception:
            return ""


# --------------------- Entrypoint ---------------------
if __name__ == "__main__":
    # Pillow is required for preview; if missing, this app isn't useful.
    if "Image" not in globals():
        messagebox.showerror("Dependency Error", "Pillow is required for preview.\n\npip install pillow")
        sys.exit(1)
    app = PDFExtractorApp()
    app.mainloop()