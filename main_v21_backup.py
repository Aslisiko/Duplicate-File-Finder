"""
Duplicate File Finder — Version 2.1
=====================================
Cross-platform (Linux / Windows / macOS) GUI application built with CustomTkinter.

New in v2.1
-----------
  * Safety     — never lets you trash every copy in a group; Preview no longer
                 launches executables/scripts; confirmation shows space freed.
  * Speed      — os.walk with early pruning of excluded folders; tiny files are
                 finished after the sample pass; per-chunk pause/cancel while
                 hashing big files; throttled progress updates.
  * Accuracy   — hard links and symlinks are no longer reported as duplicates;
                 empty files are ignored; excludes only match inside the
                 scanned folder.
  * Reliability— scan results are passed to the UI through a queue (no Tk calls
                 from the worker thread); no full re-scan after trashing.
  * Large results are rendered in batches ("Show more") so the UI stays fast.

Requirements
------------
    pip install customtkinter send2trash python-bidi arabic-reshaper
"""

from __future__ import annotations

import hashlib
import os
import platform
import queue
import re
import stat
import subprocess
import threading
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import customtkinter as ctk
from tkinter import filedialog, messagebox

# ── Safety: send2trash (Recycle Bin / Trash) ──────────────────────────────────
# NOTE: run  pip install send2trash  before using this app.
try:
    from send2trash import send2trash
    TRASH_AVAILABLE = True
except ImportError:
    TRASH_AVAILABLE = False

# ── Hebrew / RTL BiDi support ─────────────────────────────────────────────────
# pip install python-bidi arabic-reshaper
try:
    from bidi.algorithm import get_display as bidi_get_display
    import arabic_reshaper
    BIDI_AVAILABLE = True
except ImportError:
    BIDI_AVAILABLE = False


# ──────────────────────────────────────────────────────────────────────────────
# Appearance
# ──────────────────────────────────────────────────────────────────────────────
ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")

# ── Design tokens ─────────────────────────────────────────────────────────────
ROW_COLORS     = ("#2b2b2b", "#1e1e1e")   # alternating dark row backgrounds
TEXT_PRIMARY   = "#DCE4EE"                # bright white-blue — filenames
TEXT_SECONDARY = "#9BAAB8"                # muted — paths, dates
TEXT_ACCENT    = "#5dade2"                # blue — file sizes
TEXT_WARN      = "#e8a838"                # amber — oldest copy tag
COL_WEIGHTS    = [0, 4, 5, 2, 3, 1]       # checkbox, name, path, size, date, preview

RENDER_BATCH = 100          # duplicate groups drawn per "page"
SAMPLE_SIZE = 10 * 1_024    # 10 KB
PROGRESS_INTERVAL = 0.1     # seconds between progress updates

# Files that must never be "previewed" — opening them could run them.
RISKY_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".com", ".msi", ".scr", ".ps1", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".lnk", ".reg", ".jar", ".sh", ".app", ".appimage",
    ".py", ".pyw",
}


# ──────────────────────────────────────────────────────────────────────────────
# Helper utilities
# ──────────────────────────────────────────────────────────────────────────────

def format_size(size_bytes: int) -> str:
    """Human-readable file size."""
    if size_bytes >= 1_073_741_824:
        return f"{size_bytes / 1_073_741_824:.2f} GB"
    if size_bytes >= 1_048_576:
        return f"{size_bytes / 1_048_576:.2f} MB"
    if size_bytes >= 1_024:
        return f"{size_bytes / 1_024:.2f} KB"
    return f"{size_bytes} B"


def format_date(timestamp: float) -> str:
    """Unix mtime → 'YYYY-MM-DD HH:MM'."""
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d  %H:%M")


def fix_bidi(text: str) -> str:
    """
    Prepare RTL / mixed-direction text for Tkinter's LTR-only label renderer.

    Pipeline:
      1. arabic_reshaper.reshape() — contextual letter shaping
      2. bidi_get_display()        — visual reordering (BiDi algorithm)

    Degrades gracefully if libraries are missing.
    """
    if not BIDI_AVAILABLE:
        return text
    try:
        return bidi_get_display(arabic_reshaper.reshape(text))
    except Exception:
        return text


def has_rtl_chars(text: str) -> bool:
    """True if the string contains any Hebrew Unicode characters."""
    return any("\u0590" <= ch <= "\u05FF" for ch in text)


def _safe_size(path: Path) -> int:
    """File size in bytes, or 0 if the file can no longer be read."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def reveal_in_file_manager(file_path: Path) -> None:
    """Show a file in Explorer / Finder / the Linux file manager."""
    try:
        system = platform.system()
        if system == "Windows":
            subprocess.Popen(["explorer", f"/select,{file_path}"])
        elif system == "Darwin":
            subprocess.Popen(["open", "-R", str(file_path)])
        else:
            subprocess.Popen(["xdg-open", str(file_path.parent)])
    except Exception as exc:
        messagebox.showerror("Preview Error", f"Could not open folder:\n{exc}")


def open_with_system_viewer(file_path: Path) -> None:
    """
    Open a file in the OS default application (image viewer, PDF reader, etc.).

    Executables and scripts are NOT opened (that would run them); instead the
    containing folder is shown with the file selected.
    """
    if file_path.suffix.lower() in RISKY_EXTENSIONS:
        reveal_in_file_manager(file_path)
        return
    try:
        system = platform.system()
        if system == "Windows":
            os.startfile(str(file_path))            # type: ignore[attr-defined]
        elif system == "Darwin":                     # macOS
            subprocess.Popen(["open", str(file_path)])
        else:                                        # Linux / BSD
            subprocess.Popen(["xdg-open", str(file_path)])
    except Exception as exc:
        messagebox.showerror("Preview Error", f"Could not open file:\n{exc}")


# ──────────────────────────────────────────────────────────────────────────────
# Scanning engine — size → 10 KB sample → full MD5, with filters / pause / cancel
# ──────────────────────────────────────────────────────────────────────────────

class ScanCancelled(Exception):
    """Raised when the user cancels an active scan."""


def _checkpoint(pause_event: threading.Event, cancel_event: threading.Event) -> None:
    """Block while paused; raise ScanCancelled if the user cancelled."""
    while pause_event.is_set():
        if cancel_event.is_set():
            raise ScanCancelled()
        time.sleep(0.1)
    if cancel_event.is_set():
        raise ScanCancelled()


def _sample_digest(file_path: Path) -> bytes | None:
    """Hash of the first SAMPLE_SIZE bytes. Returns None on error."""
    try:
        with file_path.open("rb") as f:
            return hashlib.md5(f.read(SAMPLE_SIZE)).digest()
    except OSError:
        return None


def _full_md5(
    file_path: Path,
    pause_event: threading.Event,
    cancel_event: threading.Event,
    chunk_size: int = 1_048_576,
) -> str | None:
    """Full MD5 of a file; pause/cancel are honoured between chunks."""
    hasher = hashlib.md5()
    try:
        with file_path.open("rb") as f:
            while chunk := f.read(chunk_size):
                _checkpoint(pause_event, cancel_event)
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError:
        return None


def _normalize_extensions(raw: str) -> set[str]:
    """Parse a comma/space-separated list into normalized .ext entries."""
    parts = [p.strip().lower() for p in raw.replace(";", ",").split(",")]
    exts = set()
    for p in parts:
        if not p:
            continue
        if not p.startswith("."):
            p = f".{p}"
        exts.add(p)
    return exts


def _parse_size(raw: str) -> int | None:
    """Parse a size like '10 MB', '500kb', or '1.5g' into bytes."""
    raw = raw.strip().lower()
    if not raw:
        return None

    match = re.match(r"^([0-9]*\.?[0-9]+)\s*([a-zA-Z]*)$", raw)
    if not match:
        return None

    value = float(match.group(1))
    unit = match.group(2) or "kb"

    units = {
        "b": 1, "byte": 1, "bytes": 1,
        "k": 1024, "kb": 1024, "kib": 1024,
        "m": 1024 ** 2, "mb": 1024 ** 2, "mib": 1024 ** 2,
        "g": 1024 ** 3, "gb": 1024 ** 3, "gib": 1024 ** 3,
    }
    if unit not in units:
        return None

    return int(value * units[unit])


def _split_excludes(raw: str) -> list[str]:
    """Split excludes on commas/semicolons; keep non-empty, lowercase tokens."""
    parts = [p.strip().lower() for p in raw.replace(";", ",").split(",")]
    return [p for p in parts if p]


def _is_excluded(rel_path: Path, excludes: list[str]) -> bool:
    """
    True if an exclude token matches.

    `rel_path` is relative to the scanned folder, so a token can never match
    the folder the user chose to scan.
      * token without slash  → matches a folder/file name exactly
      * token with a slash   → matches as a substring of the relative path
    """
    if not excludes:
        return False
    parts = [p.lower() for p in rel_path.parts]
    rel_str = str(rel_path).lower().replace("\\", "/")
    for token in excludes:
        t = token.replace("\\", "/")
        if "/" in t:
            if t.strip("/") in rel_str:
                return True
        elif t in parts:
            return True
    return False


def find_duplicates(
    directory: Path,
    progress_callback=None,
    *,
    extensions: set[str] | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    excludes: list[str] | None = None,
    pause_event: threading.Event | None = None,
    cancel_event: threading.Event | None = None,
) -> list[list[Path]]:
    """
    Three-pass duplicate detection optimised for large folders.

    Pass 1 — Walk the tree and group files by exact byte size.
             Unique sizes cannot be duplicates. Empty files, symlinks and
             extra hard links to the same file are ignored.

    Pass 2 — Group by hash of the first 10 KB.
             Files of 10 KB or less are fully compared here and are final.

    Pass 3 — Full MD5 only for larger files that survived pass 2.

    Args:
        directory:         Root path to scan recursively.
        progress_callback: Optional callable(current, total, status_text).
                           `total` is 0 while the folder is still being walked.

    Returns:
        Duplicate groups (each ≥ 2 identical files), biggest wasted space first.
    """
    excludes = excludes or []
    pause_event = pause_event or threading.Event()
    cancel_event = cancel_event or threading.Event()

    last_report = 0.0

    def report(current: int, total: int, text: str) -> None:
        nonlocal last_report
        if progress_callback is None:
            return
        now = time.monotonic()
        if now - last_report >= PROGRESS_INTERVAL or (total and current >= total):
            last_report = now
            progress_callback(current, total, text)

    # ── Pass 1: walk + group by size ──────────────────────────────────────────
    size_map: dict[int, list[Path]] = defaultdict(list)
    seen_inodes: set[tuple[int, int]] = set()
    scanned = 0

    for dirpath, dirnames, filenames in os.walk(directory):
        _checkpoint(pause_event, cancel_event)
        rel_dir = Path(dirpath).relative_to(directory)

        # Prune excluded folders so they are never entered (big speed-up).
        dirnames[:] = [d for d in dirnames if not _is_excluded(rel_dir / d, excludes)]

        for name in filenames:
            if _is_excluded(rel_dir / name, excludes):
                continue
            full = Path(dirpath, name)
            if extensions and full.suffix.lower() not in extensions:
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):      # skips symlinks, sockets, etc.
                continue
            size = st.st_size
            if size == 0:                          # empty files are not interesting
                continue
            if min_size is not None and size < min_size:
                continue
            if max_size is not None and size > max_size:
                continue
            if st.st_ino:                          # hard links = same file, no space to save
                key = (st.st_dev, st.st_ino)
                if key in seen_inodes:
                    continue
                seen_inodes.add(key)

            size_map[size].append(full)
            scanned += 1
            report(0, 0, f"Scanning folders… {scanned:,} files found")

    candidates = [(size, paths) for size, paths in size_map.items() if len(paths) > 1]

    # ── Pass 2: group by 10 KB sample hash ───────────────────────────────────
    found: list[tuple[int, list[Path]]] = []        # (size, group) — final
    need_full: list[tuple[int, list[Path]]] = []    # (size, group) — need pass 3
    total2 = sum(len(paths) for _, paths in candidates)
    processed = 0

    for size, paths in candidates:
        sample_map: dict[bytes, list[Path]] = defaultdict(list)
        for fp in paths:
            _checkpoint(pause_event, cancel_event)
            processed += 1
            report(processed, total2, f"Sampling ({processed:,}/{total2:,}): {fp.name}")
            digest = _sample_digest(fp)
            if digest is not None:
                sample_map[digest].append(fp)

        for group in sample_map.values():
            if len(group) < 2:
                continue
            if size <= SAMPLE_SIZE:
                found.append((size, group))      # whole file already compared
            else:
                need_full.append((size, group))

    # ── Pass 3: full hash on the survivors ───────────────────────────────────
    total3 = sum(len(g) for _, g in need_full)
    processed = 0

    for size, group in need_full:
        hash_map: dict[str, list[Path]] = defaultdict(list)
        for fp in group:
            _checkpoint(pause_event, cancel_event)
            processed += 1
            report(processed, total3, f"Verifying ({processed:,}/{total3:,}): {fp.name}")
            digest = _full_md5(fp, pause_event, cancel_event)
            if digest is not None:
                hash_map[digest].append(fp)

        for paths in hash_map.values():
            if len(paths) > 1:
                found.append((size, paths))

    found.sort(key=lambda item: item[0] * (len(item[1]) - 1), reverse=True)
    return [sorted(paths, key=lambda p: str(p).lower()) for _, paths in found]


# ──────────────────────────────────────────────────────────────────────────────
# Main Application Window
# ──────────────────────────────────────────────────────────────────────────────

class Row(NamedTuple):
    """What the UI remembers about each rendered checkbox."""
    path: Path
    mtime: float
    group: int


class DuplicateFinderApp(ctk.CTk):
    """Root window — Duplicate File Finder v2.1."""

    def __init__(self):
        super().__init__()

        self.title("Duplicate File Finder  v2.1")
        self.geometry("1100x720")
        self.minsize(860, 540)

        # ── Internal state ────────────────────────────────────────────────────
        self._selected_directory: Path | None = None
        self._duplicate_groups: list[list[Path]] = []
        self._checkbox_map: dict[ctk.CTkCheckBox, Row] = {}
        self._group_boxes: dict[int, list[ctk.CTkCheckBox]] = {}
        self._rendered = 0
        self._more_btn: ctk.CTkButton | None = None
        self._pause_event = threading.Event()
        self._cancel_event = threading.Event()
        self._scan_thread: threading.Thread | None = None
        self._scan_queue: queue.Queue = queue.Queue()
        self._bar_indeterminate = False

        self._build_ui()

    # ── UI Construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        """Create and lay out all top-level widgets."""

        # ── Directory selector bar ────────────────────────────────────────────
        top_frame = ctk.CTkFrame(self, corner_radius=0)
        top_frame.pack(fill="x", padx=10, pady=(10, 0))

        self.dir_label = ctk.CTkLabel(
            top_frame, text="No directory selected", anchor="w", wraplength=700,
        )
        self.dir_label.pack(side="left", padx=10, pady=10, fill="x", expand=True)

        ctk.CTkButton(
            top_frame, text="📂  Choose Directory",
            width=170, command=self._choose_directory,
        ).pack(side="right", padx=10, pady=10)

        # ── Action bar ────────────────────────────────────────────────────────
        action1 = ctk.CTkFrame(self, fg_color="transparent")
        action1.pack(fill="x", padx=10, pady=(6, 0))

        self.scan_btn = ctk.CTkButton(
            action1, text="🔍  Scan for Duplicates",
            command=self._start_scan, state="disabled",
        )
        self.scan_btn.pack(side="left", padx=(0, 8))

        self.pause_btn = ctk.CTkButton(
            action1, text="⏸  Pause",
            command=self._toggle_pause, state="disabled",
            fg_color="#6c7a89", hover_color="#5b6b7a", width=110,
        )
        self.pause_btn.pack(side="left", padx=(0, 8))

        self.cancel_btn = ctk.CTkButton(
            action1, text="⛔  Cancel",
            command=self._cancel_scan, state="disabled",
            fg_color="#7f8c8d", hover_color="#6b7b7c", width=110,
        )
        self.cancel_btn.pack(side="left", padx=(0, 8))

        # "Select All" was replaced: selecting every copy would delete all of
        # them, so the safe smart-select buttons below are used instead.
        self.clear_btn = ctk.CTkButton(
            action1, text="☐  Clear Selection",
            command=self._clear_selection, state="disabled",
            fg_color="gray40", hover_color="gray30",
        )
        self.clear_btn.pack(side="left", padx=(0, 8))

        self.select_older_btn = ctk.CTkButton(
            action1, text="🕐  Select Older",
            command=self._select_older, state="disabled",
            fg_color="#5d6d7e", hover_color="#4a5568", width=130,
        )
        self.select_older_btn.pack(side="left", padx=(0, 8))

        self.select_newer_btn = ctk.CTkButton(
            action1, text="🕒  Select Newer",
            command=self._select_newer, state="disabled",
            fg_color="#5d6d7e", hover_color="#4a5568", width=130,
        )
        self.select_newer_btn.pack(side="left", padx=(0, 8))

        self.delete_btn = ctk.CTkButton(
            action1, text="🗑  Send to Trash",
            command=self._delete_selected, state="disabled",
            fg_color="#c0392b", hover_color="#96281b",
        )
        self.delete_btn.pack(side="left")

        self.summary_label = ctk.CTkLabel(action1, text="", text_color="gray60")
        self.summary_label.pack(side="right", padx=10)

        # ── Filters bar ───────────────────────────────────────────────────────
        filter_frame = ctk.CTkFrame(self, fg_color="transparent")
        filter_frame.pack(fill="x", padx=10, pady=(4, 0))

        ctk.CTkLabel(
            filter_frame, text="Filters:", text_color="gray70"
        ).pack(side="left", padx=(2, 6))

        self.ext_entry = ctk.CTkEntry(
            filter_frame, placeholder_text="Extensions: jpg, png, pdf", width=220,
        )
        self.ext_entry.pack(side="left", padx=(0, 6))

        self.min_size_entry = ctk.CTkEntry(
            filter_frame, placeholder_text="Min size (e.g. 10 MB)", width=160
        )
        self.min_size_entry.pack(side="left", padx=(0, 6))

        self.max_size_entry = ctk.CTkEntry(
            filter_frame, placeholder_text="Max size (e.g. 2 GB)", width=160
        )
        self.max_size_entry.pack(side="left", padx=(0, 6))

        self.exclude_entry = ctk.CTkEntry(
            filter_frame,
            placeholder_text="Exclude folders (comma-separated)",
            width=280,
        )
        self.exclude_entry.pack(side="left", padx=(0, 6), fill="x", expand=True)

        # ── Progress bar + status ─────────────────────────────────────────────
        self.progress_bar = ctk.CTkProgressBar(self, height=12)
        self.progress_bar.set(0)
        self.progress_bar.pack_forget()

        self.status_label = ctk.CTkLabel(
            self, text="", text_color="gray60", anchor="w",
        )
        self.status_label.pack(fill="x", padx=12, pady=(4, 0))

        # ── Column header row ─────────────────────────────────────────────────
        ctk.CTkLabel(
            self, text="Duplicate Groups", anchor="w", font=("", 13, "bold"),
        ).pack(fill="x", padx=12, pady=(8, 0))

        col_header = ctk.CTkFrame(self, fg_color="transparent")
        col_header.pack(fill="x", padx=14, pady=(2, 0))

        for label, weight in [
            ("  ✓  File Name", 4),
            ("Path",           5),
            ("Size",           2),
            ("Last Modified",  3),
            ("Preview",        1),
        ]:
            ctk.CTkLabel(
                col_header, text=label, anchor="w",
                font=("", 11, "bold"), text_color="gray55",
            ).pack(side="left", expand=True, fill="x", padx=(0, weight * 4))

        ctk.CTkFrame(self, height=1, fg_color="gray35").pack(
            fill="x", padx=12, pady=(2, 0)
        )

        # ── Scrollable results area ───────────────────────────────────────────
        self.scroll_frame = ctk.CTkScrollableFrame(self, label_text="")
        self.scroll_frame.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self._show_placeholder(
            "Choose a directory and click 'Scan for Duplicates' to begin."
        )

        # Non-blocking warning if send2trash is not installed
        if not TRASH_AVAILABLE:
            ctk.CTkLabel(
                self,
                text="⚠️  send2trash not installed — run: pip install send2trash",
                text_color="#e8a838", font=("", 11),
            ).pack(side="bottom", pady=4)

    # ── Scan: start / worker / polling ────────────────────────────────────────

    def _choose_directory(self):
        path_str = filedialog.askdirectory(title="Select Directory to Scan")
        if path_str:
            self._selected_directory = Path(path_str)
            self.dir_label.configure(text=str(self._selected_directory))
            self.scan_btn.configure(state="normal")
            self._clear_results()

    def _read_filters(self) -> dict | None:
        """Read and validate the filter boxes (main thread). None = invalid."""
        min_raw = self.min_size_entry.get()
        max_raw = self.max_size_entry.get()
        min_size = _parse_size(min_raw)
        max_size = _parse_size(max_raw)

        if min_raw.strip() and min_size is None:
            messagebox.showerror(
                "Invalid filter",
                "Invalid Min size. Use values like '10 MB', '500 KB', or '1.5 GB'.",
            )
            return None
        if max_raw.strip() and max_size is None:
            messagebox.showerror(
                "Invalid filter",
                "Invalid Max size. Use values like '10 MB', '500 KB', or '1.5 GB'.",
            )
            return None
        if min_size is not None and max_size is not None and min_size > max_size:
            messagebox.showerror(
                "Invalid filter", "Min size cannot be larger than Max size."
            )
            return None

        extensions = _normalize_extensions(self.ext_entry.get())
        return {
            "extensions": extensions or None,
            "min_size": min_size,
            "max_size": max_size,
            "excludes": _split_excludes(self.exclude_entry.get()),
        }

    def _start_scan(self):
        if not self._selected_directory:
            return
        options = self._read_filters()
        if options is None:
            return

        self._clear_results()
        self._show_placeholder("Scanning…")
        self._pause_event.clear()
        self._cancel_event.clear()
        self._set_buttons_scanning(True)

        self.progress_bar.pack(fill="x", padx=10, pady=(4, 0))
        self._set_bar_indeterminate(True)
        self.status_label.configure(text="Starting scan…")

        self._scan_queue = queue.Queue()
        self._scan_thread = threading.Thread(
            target=self._scan_worker,
            args=(self._scan_queue, self._selected_directory, options),
            daemon=True,
        )
        self._scan_thread.start()
        self.after(100, self._poll_scan_queue)

    def _scan_worker(self, q: queue.Queue, directory: Path, options: dict):
        """Runs find_duplicates() off the main thread. Never touches Tk."""
        def progress(current, total, text):
            q.put(("progress", current, total, text))

        try:
            groups = find_duplicates(
                directory,
                progress_callback=progress,
                pause_event=self._pause_event,
                cancel_event=self._cancel_event,
                **options,
            )
        except ScanCancelled:
            q.put(("cancelled",))
        except Exception as exc:
            q.put(("error", str(exc)))
        else:
            q.put(("done", groups))

    def _poll_scan_queue(self):
        """Main-thread poller: applies the latest progress, handles the result."""
        last_progress = None
        final = None
        try:
            while True:
                msg = self._scan_queue.get_nowait()
                if msg[0] == "progress":
                    last_progress = msg
                else:
                    final = msg
                    break
        except queue.Empty:
            pass

        if final is None:
            if last_progress is not None:
                self._apply_progress(*last_progress[1:])
            self.after(100, self._poll_scan_queue)
            return

        kind = final[0]
        if kind == "done":
            self._on_scan_complete(final[1])
        elif kind == "cancelled":
            self._on_scan_cancelled()
        else:
            self._on_scan_error(final[1])

    def _apply_progress(self, current: int, total: int, text: str):
        if total > 0:
            if self._bar_indeterminate:
                self._set_bar_indeterminate(False)
            self.progress_bar.set(current / total)
        # Don't overwrite "paused" / "cancelling" messages with stale updates.
        if not self._pause_event.is_set() and not self._cancel_event.is_set():
            self.status_label.configure(text=text)

    def _set_bar_indeterminate(self, indeterminate: bool):
        if indeterminate:
            self.progress_bar.configure(mode="indeterminate")
            self.progress_bar.start()
        else:
            self.progress_bar.stop()
            self.progress_bar.configure(mode="determinate")
            self.progress_bar.set(0)
        self._bar_indeterminate = indeterminate

    def _finish_progress(self):
        if self._bar_indeterminate:
            self._set_bar_indeterminate(False)

    def _on_scan_complete(self, groups: list[list[Path]]):
        self._finish_progress()
        self._duplicate_groups = groups
        self._set_buttons_scanning(False)
        self.progress_bar.set(1)

        if not groups:
            self.status_label.configure(text="✅  No duplicates found.")
            self._show_placeholder("No duplicates found in the selected directory.")
            return

        self._update_summary()
        self.status_label.configure(
            text=f"Scan complete — {len(groups)} duplicate group(s) found."
        )
        self._render_results()

    def _on_scan_error(self, message: str):
        self._finish_progress()
        self._set_buttons_scanning(False)
        self._show_placeholder("The scan failed.")
        self.status_label.configure(text=f"Error: {message}")
        messagebox.showerror("Scan Error", f"An error occurred:\n{message}")

    def _on_scan_cancelled(self):
        self._finish_progress()
        self._set_buttons_scanning(False)
        self._show_placeholder("Scan cancelled.")
        self.status_label.configure(text="Scan cancelled.")

    # ── Results rendering ─────────────────────────────────────────────────────

    def _render_results(self):
        """Draw the first batch of groups from self._duplicate_groups."""
        self._clear_scroll()
        self._checkbox_map.clear()
        self._group_boxes.clear()
        self._rendered = 0
        self._render_batch()

    def _render_batch(self):
        """Draw the next RENDER_BATCH groups plus a 'Show more' button if needed."""
        if self._more_btn is not None:
            self._more_btn.destroy()
            self._more_btn = None

        groups = self._duplicate_groups
        end = min(self._rendered + RENDER_BATCH, len(groups))
        for gi in range(self._rendered, end):
            self._render_group(gi, groups[gi])
        self._rendered = end

        remaining = len(groups) - end
        if remaining > 0:
            self._more_btn = ctk.CTkButton(
                self.scroll_frame,
                text=f"Show more…  ({remaining} more group(s))",
                command=self._render_batch,
                fg_color="#3a4a5c", hover_color="#4a6080",
            )
            self._more_btn.pack(pady=12)

    def _render_group(self, gi: int, group: list[Path]):
        """
        Build one card for a duplicate group.

        Grid columns per file row:
          [0] checkbox  [1] filename  [2] path  [3] size  [4] date  [5] preview
        """
        file_meta: list[tuple[Path, int, float]] = []
        for fp in group:
            try:
                st = fp.stat()
                file_meta.append((fp, st.st_size, st.st_mtime))
            except OSError:
                file_meta.append((fp, 0, 0.0))

        file_size = file_meta[0][1] if file_meta else 0
        mtimes    = [m for _, _, m in file_meta]
        mtime_min = min(mtimes) if mtimes else 0
        mtime_max = max(mtimes) if mtimes else 0

        self._group_boxes[gi] = []

        # ── Group header card ─────────────────────────────────────────────────
        group_frame = ctk.CTkFrame(self.scroll_frame)
        group_frame.pack(fill="x", padx=4, pady=(8, 0))

        for col_idx, weight in enumerate(COL_WEIGHTS):
            group_frame.grid_columnconfigure(
                col_idx, weight=weight, minsize=28 if col_idx == 0 else 55,
            )

        ctk.CTkLabel(
            group_frame,
            text=(
                f"  Group {gi + 1}  —  {format_size(file_size)} each"
                f"  ({len(group)} identical files)"
            ),
            font=("", 12, "bold"), anchor="w",
        ).grid(row=0, column=0, columnspan=6, sticky="ew", padx=10, pady=(8, 2))

        ctk.CTkFrame(group_frame, height=1, fg_color="gray40").grid(
            row=1, column=0, columnspan=6, sticky="ew", padx=10
        )

        # ── File rows ─────────────────────────────────────────────────────────
        for row_idx, (file_path, size_bytes, mtime) in enumerate(file_meta):
            base_row  = row_idx * 2 + 2
            row_color = ROW_COLORS[row_idx % 2]

            row_frame = ctk.CTkFrame(group_frame, fg_color=row_color, corner_radius=4)
            row_frame.grid(
                row=base_row, column=0, columnspan=6,
                sticky="ew", padx=6, pady=(2, 0),
            )
            for col_idx, weight in enumerate(COL_WEIGHTS):
                row_frame.grid_columnconfigure(
                    col_idx, weight=weight, minsize=28 if col_idx == 0 else 55,
                )

            # Col 0 — Checkbox
            cb = ctk.CTkCheckBox(row_frame, text="", width=28, hover_color=row_color)
            cb.grid(row=0, column=0, padx=(8, 4), pady=8, sticky="w")
            self._checkbox_map[cb] = Row(file_path, mtime, gi)
            self._group_boxes[gi].append(cb)

            # Col 1 — File name (BiDi-corrected; amber if oldest copy)
            is_rtl       = has_rtl_chars(file_path.name)
            display_name = fix_bidi(file_path.name)
            name_color   = (
                TEXT_WARN
                if (mtime == mtime_min and mtime_min != mtime_max)
                else TEXT_PRIMARY
            )
            ctk.CTkLabel(
                row_frame, text=display_name, text_color=name_color,
                fg_color="transparent", font=("", 12, "bold"),
                anchor="e" if is_rtl else "w", wraplength=220,
            ).grid(row=0, column=1, padx=(0, 8), pady=8, sticky="ew")

            # Col 2 — Parent path (BiDi-corrected)
            ctk.CTkLabel(
                row_frame, text=fix_bidi(str(file_path.parent)),
                text_color=TEXT_SECONDARY, fg_color="transparent",
                font=("", 11), anchor="e" if is_rtl else "w", wraplength=260,
            ).grid(row=0, column=2, padx=(0, 8), pady=8, sticky="ew")

            # Col 3 — File size
            ctk.CTkLabel(
                row_frame, text=format_size(size_bytes), text_color=TEXT_ACCENT,
                fg_color="transparent", font=("", 11), anchor="center",
            ).grid(row=0, column=3, padx=(0, 8), pady=8, sticky="ew")

            # Col 4 — Last modified date
            ctk.CTkLabel(
                row_frame, text=format_date(mtime) if mtime else "—",
                text_color=TEXT_SECONDARY, fg_color="transparent",
                font=("", 11), anchor="w",
            ).grid(row=0, column=4, padx=(0, 8), pady=8, sticky="ew")

            # Col 5 — Preview button
            ctk.CTkButton(
                row_frame, text="👁", width=36, height=26,
                fg_color="#3a4a5c", hover_color="#4a6080", font=("", 13),
                command=lambda p=file_path: open_with_system_viewer(p),
            ).grid(row=0, column=5, padx=(0, 8), pady=6, sticky="e")

        # Bottom spacer
        ctk.CTkFrame(group_frame, height=6, fg_color="transparent").grid(
            row=len(file_meta) * 2 + 2, column=0, columnspan=6
        )

    # ── Selection actions ─────────────────────────────────────────────────────

    def _clear_selection(self):
        """Uncheck every checkbox."""
        for cb in self._checkbox_map:
            cb.deselect()

    def _select_older(self):
        """Check the older copies in each group; keep the newest."""
        self._smart_select(keep="newest")

    def _select_newer(self):
        """Check the newer copies in each group; keep the oldest."""
        self._smart_select(keep="oldest")

    def _smart_select(self, keep: str):
        """
        In every rendered group, check all files except one keeper.

        keep='newest' → keeper is the file with the highest mtime.
        keep='oldest' → keeper is the file with the lowest mtime.
        On a tie the first file in the group is kept, so exactly one copy
        always stays unchecked.
        """
        pick = max if keep == "newest" else min
        for boxes in self._group_boxes.values():
            if not boxes:
                continue
            keeper = pick(boxes, key=lambda cb: self._checkbox_map[cb].mtime)
            for cb in boxes:
                if cb is keeper:
                    cb.deselect()
                else:
                    cb.select()

    # ── Trash ─────────────────────────────────────────────────────────────────

    def _delete_selected(self):
        """Send all checked files to the system Recycle Bin / Trash."""
        if not TRASH_AVAILABLE:
            messagebox.showerror(
                "send2trash Missing",
                "Please install send2trash:\n\n    pip install send2trash\n\n"
                "Then restart the app.",
            )
            return

        checked = [
            (cb, row) for cb, row in self._checkbox_map.items() if cb.get()
        ]
        if not checked:
            messagebox.showinfo(
                "Nothing Selected",
                "Please check at least one file to send to Trash.",
            )
            return

        # Safety: at least one copy of every group must stay.
        per_group: dict[int, int] = defaultdict(int)
        for _, row in checked:
            per_group[row.group] += 1
        unsafe = sorted(
            gi for gi, n in per_group.items() if n >= len(self._group_boxes[gi])
        )
        if unsafe:
            shown = ", ".join(str(gi + 1) for gi in unsafe[:10])
            more = "…" if len(unsafe) > 10 else ""
            messagebox.showwarning(
                "Keep at least one copy",
                "Every copy is checked in group(s): "
                f"{shown}{more}\n\nUncheck one file in each of these groups "
                "so a copy is kept, then try again.",
            )
            return

        total_bytes = sum(_safe_size(row.path) for _, row in checked)
        confirm = messagebox.askyesno(
            "Confirm",
            f"Send {len(checked)} file(s) ({format_size(total_bytes)}) "
            "to the Recycle Bin / Trash?\n\n"
            "You can restore them from Trash if needed.",
        )
        if not confirm:
            return

        trashed: list[Path] = []
        failed: list[tuple[Path, str]] = []
        for _, row in checked:
            try:
                send2trash(str(row.path))
                trashed.append(row.path)
            except Exception as exc:
                failed.append((row.path, str(exc)))

        msg = [f"✅ Sent {len(trashed)} file(s) to Trash."]
        if failed:
            lines = "\n".join(f"  • {p.name}: {r}" for p, r in failed)
            msg.append(f"\n⚠️ Failed ({len(failed)}):\n{lines}")
        messagebox.showinfo("Done", "\n".join(msg))

        self._remove_trashed(trashed)

    def _remove_trashed(self, trashed: list[Path]):
        """Drop trashed files from the results and redraw — no re-scan needed."""
        gone = set(trashed)
        new_groups: list[list[Path]] = []
        for group in self._duplicate_groups:
            remaining = [p for p in group if p not in gone]
            if len(remaining) > 1:
                new_groups.append(remaining)
        self._duplicate_groups = new_groups

        self._checkbox_map.clear()
        self._group_boxes.clear()
        if not new_groups:
            self.summary_label.configure(text="")
            self._show_placeholder("No duplicates left. 🎉")
            self.status_label.configure(text="All duplicates handled.")
            self._set_smart_buttons("disabled")
            return

        self._update_summary()
        self.status_label.configure(
            text=f"{len(new_groups)} duplicate group(s) remaining."
        )
        self._render_results()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _update_summary(self):
        wasted = sum(
            _safe_size(grp[0]) * (len(grp) - 1) for grp in self._duplicate_groups
        )
        dup_count = sum(len(g) - 1 for g in self._duplicate_groups)
        self.summary_label.configure(
            text=(
                f"{len(self._duplicate_groups)} group(s)  ·  "
                f"{dup_count} duplicate(s)  ·  "
                f"{format_size(wasted)} wasted"
            )
        )

    def _clear_scroll(self):
        for widget in self.scroll_frame.winfo_children():
            widget.destroy()
        self._more_btn = None

    def _show_placeholder(self, text: str):
        self._clear_scroll()
        ctk.CTkLabel(
            self.scroll_frame, text=text, text_color="gray50",
        ).pack(pady=40)

    def _clear_results(self):
        self._duplicate_groups = []
        self._checkbox_map.clear()
        self._group_boxes.clear()
        self._rendered = 0
        self.summary_label.configure(text="")
        self._show_placeholder(
            "Choose a directory and click 'Scan for Duplicates' to begin."
        )

    def _set_buttons_scanning(self, scanning: bool):
        self.scan_btn.configure(state="disabled" if scanning else "normal")
        self.pause_btn.configure(state="normal" if scanning else "disabled")
        self.cancel_btn.configure(state="normal" if scanning else "disabled")
        if not scanning:
            self.pause_btn.configure(text="⏸  Pause")
            self._pause_event.clear()
        has_results = bool(self._duplicate_groups)
        self._set_smart_buttons(
            "normal" if (not scanning and has_results) else "disabled"
        )

    def _toggle_pause(self):
        if self._pause_event.is_set():
            self._pause_event.clear()
            self.pause_btn.configure(text="⏸  Pause")
            self.status_label.configure(text="Resuming scan…")
        else:
            self._pause_event.set()
            self.pause_btn.configure(text="▶  Resume")
            self.status_label.configure(text="Scan paused.")

    def _cancel_scan(self):
        if self._cancel_event.is_set():
            return
        self._cancel_event.set()
        self._pause_event.clear()
        self.status_label.configure(text="Cancelling scan…")

    def _set_smart_buttons(self, state: str):
        for btn in (
            self.clear_btn,
            self.select_older_btn,
            self.select_newer_btn,
            self.delete_btn,
        ):
            btn.configure(state=state)


# ──────────────────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = DuplicateFinderApp()
    app.mainloop()
