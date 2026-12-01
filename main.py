"""
Duplicate File Finder — Version 2.3
===================================
Cross-platform (Linux / Windows / macOS) GUI application built with CustomTkinter.

New in v2.3
-----------
  * Always-visible filter labels and examples in a clearer, modern filter card.
  * Compare duplicates across two selected folders, or scan inside one folder.
  * Modern sidebar layout, saved folder/filter settings, search and sorting.
  * Image and optional video thumbnails with a separate Show in Folder action.
  * Retains safe trashing, worker-queue progress, responsive cancellation,
    hard-link/symlink handling, and batched rendering.

Requirements
------------
    pip install customtkinter send2trash pillow python-bidi arabic-reshaper

Optional video thumbnails:
    pip install opencv-python-headless
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import queue
import re
import stat
import subprocess
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

import customtkinter as ctk
from PIL import Image, ImageOps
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

try:
    import cv2
except (ImportError, OSError):
    cv2 = None

# ──────────────────────────────────────────────────────────────────────────────
# Appearance
# ──────────────────────────────────────────────────────────────────────────────
ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")

# ── Design tokens ─────────────────────────────────────────────────────────────
ROW_COLORS     = (("#ffffff", "#202733"), ("#f3f6fa", "#1a202a"))
TEXT_PRIMARY   = ("#1f2937", "#DCE4EE")
TEXT_SECONDARY = ("#64748b", "#9BAAB8")
TEXT_ACCENT    = ("#2878c6", "#5dade2")
TEXT_WARN      = ("#b7791f", "#e8a838")
COL_WEIGHTS    = [0, 4, 5, 2, 3, 1]
COL_MIN_WIDTHS = (43, 130, 200, 70, 110, 125)
COL_CELL_WIDTHS = {1: 120, 2: 190, 3: 60, 4: 100, 5: 125}

RENDER_BATCH = 100          # duplicate groups drawn per "page"
SAMPLE_SIZE = 10 * 1_024    # 10 KB
PROGRESS_INTERVAL = 0.1     # seconds between progress updates
APP_VERSION = "2.3"
THUMBNAIL_SIZE = (100, 72)
IMAGE_EXTENSIONS = {".bmp", ".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}
VIDEO_EXTENSIONS = {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".wmv"}
SETTINGS_PATH = (
    Path(os.environ.get("APPDATA", Path.home() / ".config"))
    / "DuplicateFileFinder"
    / "settings.json"
)


def _configure_result_columns(frame: ctk.CTkFrame) -> None:
    for col_idx, weight in enumerate(COL_WEIGHTS):
        frame.grid_columnconfigure(
            col_idx,
            weight=weight,
            minsize=round(frame._apply_widget_scaling(COL_MIN_WIDTHS[col_idx])),
            uniform="duplicate-results" if col_idx else None,
        )


# Files that must never be "previewed" — opening them could run them.
RISKY_EXTENSIONS = {
    ".exe", ".bat", ".cmd", ".com", ".msi", ".scr", ".ps1", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".lnk", ".reg", ".jar", ".sh", ".app", ".appimage",
    ".py", ".pyw", ".hta", ".desktop", ".url", ".webloc",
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


def display_filename(name: str) -> str:
    """Reorder RTL filename text separately from its left-to-right extension."""
    suffix = Path(name).suffix
    if not suffix:
        return fix_bidi(name)
    stem = name[:-len(suffix)]
    return f"{fix_bidi(stem)}\u200e{suffix}"


def display_path(path: Path) -> str:
    """Format path components independently so RTL names do not move separators."""
    parts = path.parts
    if path.anchor:
        parts = parts[1:]
    return f"{path.anchor}{os.sep.join(display_filename(part) for part in parts)}"


def has_rtl_chars(text: str) -> bool:
    """True if the string contains a character with a right-to-left bidi class."""
    return any(unicodedata.bidirectional(ch) in {"R", "AL", "AN"} for ch in text)


def _make_thumbnail(file_path: Path) -> Image.Image | None:
    """Load a small image/video preview; return None if the format is unavailable."""
    try:
        if file_path.suffix.lower() in IMAGE_EXTENSIONS:
            with Image.open(file_path) as source:
                thumbnail = ImageOps.exif_transpose(source)
                thumbnail.thumbnail(THUMBNAIL_SIZE)
                return thumbnail.convert("RGB").copy()
        if file_path.suffix.lower() in VIDEO_EXTENSIONS and cv2 is not None:
            capture = cv2.VideoCapture(str(file_path))
            try:
                if not capture.isOpened():
                    return None
                frame_count = capture.get(cv2.CAP_PROP_FRAME_COUNT)
                if frame_count > 1:
                    capture.set(cv2.CAP_PROP_POS_FRAMES, int(frame_count * 0.1))
                success, frame = capture.read()
                if not success:
                    return None
                rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                thumbnail = Image.fromarray(rgb_frame)
                thumbnail.thumbnail(THUMBNAIL_SIZE)
                return thumbnail
            finally:
                capture.release()
    except (OSError, ValueError):
        return None
    return None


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
            _checkpoint(pause_event, cancel_event)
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
    directory: Path | list[Path],
    progress_callback=None,
    *,
    cross_directories_only: bool = False,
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
        directory:         One root path, or a list of roots to scan recursively.
        progress_callback: Optional callable(phase, current, total, status_text).
                           `total` is 0 while folders are being walked.
        cross_directories_only: Return only groups spanning multiple roots.

    Returns:
        Duplicate groups (each ≥ 2 identical files), biggest wasted space first.
    """
    excludes = excludes or []
    pause_event = pause_event or threading.Event()
    cancel_event = cancel_event or threading.Event()
    directories = [directory] if isinstance(directory, Path) else directory
    path_roots: dict[Path, int] = {}

    last_report = 0.0

    def report(phase: str, current: int, total: int, text: str) -> None:
        nonlocal last_report
        if progress_callback is None:
            return
        now = time.monotonic()
        if now - last_report >= PROGRESS_INTERVAL or (total and current >= total):
            last_report = now
            progress_callback(phase, current, total, text)

    # ── Pass 1: walk + group by size ──────────────────────────────────────────
    size_map: dict[int, list[Path]] = defaultdict(list)
    seen_inodes: set[tuple[int, int]] = set()
    scanned = 0

    for root_index, root in enumerate(directories):
        root = root.resolve()
        for dirpath, dirnames, filenames in os.walk(root):
            _checkpoint(pause_event, cancel_event)
            rel_dir = Path(dirpath).relative_to(root)

            # Prune excluded folders so they are never entered (big speed-up).
            dirnames[:] = [
                name for name in dirnames
                if not _is_excluded(rel_dir / name, excludes)
            ]

            for name in filenames:
                _checkpoint(pause_event, cancel_event)
                if _is_excluded(rel_dir / name, excludes):
                    continue
                full = Path(dirpath, name)
                if extensions and full.suffix.lower() not in extensions:
                    continue
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):  # skips symlinks, sockets, etc.
                    continue
                size = st.st_size
                if size == 0:  # empty files cannot save storage space
                    continue
                if min_size is not None and size < min_size:
                    continue
                if max_size is not None and size > max_size:
                    continue
                if st.st_ino:  # hard links refer to the same stored file
                    key = (st.st_dev, st.st_ino)
                    if key in seen_inodes:
                        continue
                    seen_inodes.add(key)

                if full not in path_roots:
                    path_roots[full] = root_index
                    size_map[size].append(full)
                    scanned += 1
                    report(
                        "Scanning", 0, 0,
                        f"Scanning folders… {scanned:,} files found · {name}",
                    )

    candidates = [
        (size, paths)
        for size, paths in size_map.items()
        if len(paths) > 1
        and (
            not cross_directories_only
            or len({path_roots[path] for path in paths}) > 1
        )
    ]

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
            report(
                "Sampling", processed, total2,
                f"Sampling ({processed:,}/{total2:,}): {fp.name}",
            )
            digest = _sample_digest(fp)
            if digest is not None:
                sample_map[digest].append(fp)

        for group in sample_map.values():
            if len(group) < 2:
                continue
            if cross_directories_only and len(
                {path_roots[path] for path in group}
            ) < 2:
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
            report(
                "Verifying", processed, total3,
                f"Verifying ({processed:,}/{total3:,}): {fp.name}",
            )
            digest = _full_md5(fp, pause_event, cancel_event)
            if digest is not None:
                hash_map[digest].append(fp)

        for paths in hash_map.values():
            if len(paths) > 1 and (
                not cross_directories_only
                or len({path_roots[path] for path in paths}) > 1
            ):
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
    """Root window — Duplicate File Finder v2.3."""

    def __init__(self):
        super().__init__()

        self.title(f"Duplicate File Finder  v{APP_VERSION}")
        self.geometry("1320x860")
        self.minsize(1080, 680)
        self.configure(fg_color=("#f4f6fa", "#11151c"))

        # ── Internal state ────────────────────────────────────────────────────
        self._selected_directories: list[Path | None] = [None, None]
        self._duplicate_groups: list[list[Path]] = []
        self._visible_group_indices: list[int] = []
        self._selected_paths: set[Path] = set()
        self._checkbox_map: dict[ctk.CTkCheckBox, Row] = {}
        self._group_boxes: dict[int, list[ctk.CTkCheckBox]] = {}
        self._thumbnail_labels: dict[int, ctk.CTkLabel] = {}
        self._thumbnail_refs: dict[int, ctk.CTkImage] = {}
        self._thumbnail_results: queue.Queue = queue.Queue()
        self._thumbnail_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="duplicate-thumbnails"
        )
        self._thumbnail_lock = threading.Lock()
        self._thumbnail_futures: set[Future] = set()
        self._pending_thumbnails = 0
        self._thumbnail_polling = False
        self._view_generation = 0
        self._search_after_id: str | None = None
        self._rendered = 0
        self._more_btn: ctk.CTkButton | None = None
        self._pause_event = threading.Event()
        self._cancel_event = threading.Event()
        self._scan_thread: threading.Thread | None = None
        self._scan_queue: queue.Queue = queue.Queue()
        self._bar_indeterminate = False

        self._build_ui()
        self._load_settings()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ── UI Construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        """Build a clean sidebar-and-results layout with soft, modern styling."""
        sidebar_container = ctk.CTkFrame(
            self, width=300, corner_radius=0, fg_color=("#edf1f7", "#191e27")
        )
        sidebar_container.pack(side="left", fill="y")
        sidebar_container.pack_propagate(False)
        sidebar = ctk.CTkScrollableFrame(
            sidebar_container, width=300, corner_radius=0,
            fg_color=("#edf1f7", "#191e27"),
        )
        sidebar.pack(fill="both", expand=True)

        ctk.CTkLabel(
            sidebar, text="Duplicate Finder", font=("Segoe UI", 23, "bold"),
            anchor="w",
        ).pack(fill="x", padx=22, pady=(24, 2))
        ctk.CTkLabel(
            sidebar, text=f"VERSION {APP_VERSION}", text_color=TEXT_SECONDARY,
            font=("Segoe UI", 10, "bold"), anchor="w",
        ).pack(fill="x", padx=24, pady=(0, 22))

        ctk.CTkLabel(
            sidebar, text="FOLDERS", font=("Segoe UI", 10, "bold"),
            text_color=TEXT_SECONDARY, anchor="w",
        ).pack(fill="x", padx=22, pady=(0, 8))
        self.dir_labels: list[ctk.CTkLabel] = []
        self.folder_buttons: list[ctk.CTkButton] = []
        for index in range(2):
            folder_card = ctk.CTkFrame(
                sidebar, corner_radius=14, fg_color=("#ffffff", "#222a36")
            )
            folder_card.pack(fill="x", padx=14, pady=5)
            ctk.CTkLabel(
                folder_card,
                text="Folder 1" if index == 0 else "Folder 2 (optional)",
                font=("Segoe UI", 12, "bold"), anchor="w",
            ).pack(fill="x", padx=12, pady=(10, 0))
            label = ctk.CTkLabel(
                folder_card, text="Not selected", text_color=TEXT_SECONDARY,
                anchor="w", justify="left", wraplength=220,
            )
            label.pack(fill="x", padx=12, pady=(4, 8))
            self.dir_labels.append(label)
            folder_button = ctk.CTkButton(
                folder_card, text="Choose folder", height=30, corner_radius=9,
                command=lambda slot=index: self._choose_directory(slot),
            )
            folder_button.pack(fill="x", padx=10, pady=(0, 10))
            self.folder_buttons.append(folder_button)

        self.scan_btn = ctk.CTkButton(
            sidebar, text="Scan for duplicates", height=42, corner_radius=12,
            font=("Segoe UI", 13, "bold"), state="disabled",
            fg_color=("#248a5a", "#238653"),
            hover_color=("#1f754d", "#1c7046"),
            command=self._start_scan,
        )
        self.scan_btn.pack(fill="x", padx=14, pady=(16, 8))
        if not TRASH_AVAILABLE:
            ctk.CTkLabel(
                sidebar, text="Install Send2Trash to enable safe cleanup.",
                text_color=TEXT_WARN, wraplength=235, justify="left",
            ).pack(fill="x", padx=18, pady=(8, 0))

        ctk.CTkLabel(
            sidebar, text="FILTERS", font=("Segoe UI", 10, "bold"),
            text_color=TEXT_SECONDARY, anchor="w",
        ).pack(fill="x", padx=22, pady=(18, 8))
        filter_card = ctk.CTkFrame(
            sidebar, corner_radius=14, fg_color=("#ffffff", "#222a36")
        )
        filter_card.pack(fill="x", padx=14, pady=(0, 5))

        filter_header = ctk.CTkFrame(filter_card, fg_color="transparent")
        filter_header.pack(fill="x", padx=11, pady=(10, 8))
        ctk.CTkLabel(
            filter_header, text="Refine your scan",
            font=("Segoe UI", 12, "bold"), anchor="w",
        ).pack(side="left")
        ctk.CTkLabel(
            filter_header, text="OPTIONAL",
            font=("Segoe UI", 8, "bold"), text_color=TEXT_ACCENT,
            fg_color=("#e8f2ff", "#243b52"), corner_radius=6,
        ).pack(side="right")

        filter_fields = ctk.CTkFrame(filter_card, fg_color="transparent")
        filter_fields.pack(fill="x", padx=11, pady=(0, 4))

        def add_filter_field(label: str, hint: str, example: str) -> ctk.CTkEntry:
            field = ctk.CTkFrame(filter_fields, fg_color="transparent")
            field.pack(fill="x", pady=(0, 8))
            label_row = ctk.CTkFrame(field, fg_color="transparent")
            label_row.pack(fill="x")
            ctk.CTkLabel(
                label_row, text=label, font=("Segoe UI", 10, "bold"),
                anchor="w",
            ).pack(side="left")
            ctk.CTkLabel(
                label_row, text=hint, font=("Segoe UI", 9),
                text_color=TEXT_SECONDARY, anchor="e",
            ).pack(side="right")
            entry = ctk.CTkEntry(
                field, placeholder_text=example, height=32, corner_radius=9,
            )
            entry.pack(fill="x", pady=(3, 0))
            return entry

        self.ext_entry = add_filter_field(
            "File extensions", "Comma-separated", "e.g. jpg, png, pdf",
        )
        self.min_size_entry = add_filter_field(
            "Minimum size", "Keep files above", "e.g. 10 MB",
        )
        self.max_size_entry = add_filter_field(
            "Maximum size", "Keep files below", "e.g. 2 GB",
        )
        self.exclude_entry = add_filter_field(
            "Exclude folders", "Names or paths", "e.g. cache, temp",
        )
        self.filter_entries = [
            self.ext_entry, self.min_size_entry,
            self.max_size_entry, self.exclude_entry,
        ]

        content = ctk.CTkFrame(self, fg_color="transparent", corner_radius=0)
        content.pack(side="left", fill="both", expand=True, padx=22, pady=20)

        header = ctk.CTkFrame(content, fg_color="transparent")
        header.pack(fill="x", pady=(0, 14))
        ctk.CTkLabel(
            header, text="Your duplicate files", font=("Segoe UI", 25, "bold"),
            anchor="w",
        ).pack(side="left")
        self.summary_label = ctk.CTkLabel(
            header, text="", text_color=TEXT_SECONDARY, font=("Segoe UI", 12),
        )
        self.summary_label.pack(side="right")

        progress_card = ctk.CTkFrame(
            content, corner_radius=14, fg_color=("#ffffff", "#191e27")
        )
        progress_card.pack(fill="x", pady=(0, 12))
        self.status_label = ctk.CTkLabel(
            progress_card, text="Choose a folder to get started.",
            anchor="w", text_color=TEXT_SECONDARY,
        )
        self.status_label.pack(fill="x", padx=16, pady=(12, 4))
        self.progress_phase_label = ctk.CTkLabel(
            progress_card, text="READY", anchor="w",
            font=("Segoe UI", 9, "bold"), text_color=TEXT_ACCENT,
        )
        self.progress_phase_label.pack(fill="x", padx=16, pady=(0, 2))
        self.progress_bar = ctk.CTkProgressBar(progress_card, height=9)
        self.progress_bar.set(0)
        self.progress_bar.pack(fill="x", padx=16, pady=(4, 12))
        self.progress_bar.pack_forget()

        action_bar = ctk.CTkFrame(content, fg_color="transparent")
        action_bar.pack(fill="x", pady=(0, 10))
        self.pause_btn = ctk.CTkButton(
            action_bar, text="Pause", width=90, state="disabled",
            command=self._toggle_pause, corner_radius=10,
        )
        self.pause_btn.pack(side="left", padx=(0, 7))
        self.cancel_btn = ctk.CTkButton(
            action_bar, text="Cancel scan", width=105, state="disabled",
            command=self._cancel_scan, corner_radius=10,
            fg_color="#e25757", hover_color="#c74444",
        )
        self.cancel_btn.pack(side="left", padx=(0, 14))
        self.clear_btn = ctk.CTkButton(
            action_bar, text="Clear selection", state="disabled",
            command=self._clear_selection, corner_radius=10,
            fg_color=("#e5eaf2", "#2a3340"),
            text_color=("#344054", "#e7edf5"),
        )
        self.clear_btn.pack(side="left", padx=(0, 7))
        self.select_older_btn = ctk.CTkButton(
            action_bar, text="Select older", state="disabled",
            command=self._select_older, corner_radius=10,
            fg_color=("#e5eaf2", "#2a3340"),
            text_color=("#344054", "#e7edf5"),
        )
        self.select_older_btn.pack(side="left", padx=4)
        self.select_newer_btn = ctk.CTkButton(
            action_bar, text="Select newer", state="disabled",
            command=self._select_newer, corner_radius=10,
            fg_color=("#e5eaf2", "#2a3340"),
            text_color=("#344054", "#e7edf5"),
        )
        self.select_newer_btn.pack(side="left", padx=4)
        self.delete_btn = ctk.CTkButton(
            action_bar, text="Move to Trash", state="disabled",
            command=self._delete_selected, corner_radius=10,
            fg_color="#d84e4e", hover_color="#bd3d3d",
        )
        self.delete_btn.pack(side="right", padx=(8, 0))

        result_tools = ctk.CTkFrame(content, fg_color="transparent")
        result_tools.pack(fill="x", pady=(0, 8))
        self.search_entry = ctk.CTkEntry(
            result_tools, placeholder_text="Search file names and paths…",
            height=36,
        )
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(0, 8))
        self.search_entry.bind("<KeyRelease>", self._schedule_search_update)
        self.sort_menu = ctk.CTkComboBox(
            result_tools,
            values=["Largest space saved", "Most copies", "Name A–Z"],
            width=190, height=36, command=self._apply_result_view,
        )
        self.sort_menu.set("Largest space saved")
        self.sort_menu.pack(side="right")

        column_headers = ctk.CTkFrame(content, fg_color="transparent")
        column_headers.pack(fill="x", padx=4, pady=(0, 5))
        header_table = ctk.CTkFrame(column_headers, fg_color="transparent")
        # Match the scrollable result rows' canvas and card insets.
        header_table.pack(fill="x", padx=(20, 22))
        _configure_result_columns(header_table)
        for col_idx, label in (
            (1, "FILE"), (2, "LOCATION"), (3, "SIZE"),
            (4, "MODIFIED"), (5, "ACTIONS"),
        ):
            ctk.CTkLabel(
                header_table, text=label,
                anchor="e" if col_idx == 5 else "w",
                font=("Segoe UI", 9, "bold"), text_color=TEXT_SECONDARY,
            ).grid(
                row=0, column=col_idx, padx=(0, 8), pady=(0, 0), sticky="ew",
            )

        self.scroll_frame = ctk.CTkScrollableFrame(
            content, label_text="", corner_radius=14,
            fg_color=("#ffffff", "#191e27"),
        )
        self.scroll_frame.pack(fill="both", expand=True)
        self._show_placeholder("Select a folder, then start a scan.")

    # ── Scan: start / worker / polling ────────────────────────────────────────

    def _choose_directory(self, slot: int):
        path_str = filedialog.askdirectory(title=f"Select Folder {slot + 1}")
        if path_str:
            self._selected_directories[slot] = Path(path_str)
            self.dir_labels[slot].configure(text=display_path(Path(path_str)))
            self.scan_btn.configure(
                state="normal" if self._selected_directories[0] else "disabled"
            )
            self._clear_results()
            error = self._save_settings()
            if error:
                self.status_label.configure(text=f"Could not save settings: {error}")

    def _load_settings(self):
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            messagebox.showwarning(
                "Settings unavailable",
                f"Saved settings could not be loaded:\n{exc}",
            )
            return
        if not isinstance(data, dict):
            messagebox.showwarning(
                "Settings unavailable",
                "Saved settings must contain a JSON object.",
            )
            return

        folders = data.get("folders", [])
        if isinstance(folders, list):
            for index, value in enumerate(folders[:2]):
                if isinstance(value, str) and value:
                    path = Path(value)
                    if path.is_dir():
                        self._selected_directories[index] = path
                        self.dir_labels[index].configure(text=display_path(path))
                    else:
                        self.dir_labels[index].configure(text="Folder not found")

        filters = data.get("filters", {})
        if isinstance(filters, dict):
            for key, entry in (
                ("extensions", self.ext_entry),
                ("min_size", self.min_size_entry),
                ("max_size", self.max_size_entry),
                ("excludes", self.exclude_entry),
            ):
                value = filters.get(key)
                if isinstance(value, str):
                    entry.insert(0, value)

        search = data.get("search")
        if isinstance(search, str):
            self.search_entry.insert(0, search)
        sort_mode = data.get("sort")
        if sort_mode in {"Largest space saved", "Most copies", "Name A–Z"}:
            self.sort_menu.set(sort_mode)

        self.scan_btn.configure(
            state="normal" if self._selected_directories[0] else "disabled"
        )

    def _save_settings(self) -> str | None:
        settings = {
            "folders": [
                str(path) if path is not None else ""
                for path in self._selected_directories
            ],
            "filters": {
                "extensions": self.ext_entry.get(),
                "min_size": self.min_size_entry.get(),
                "max_size": self.max_size_entry.get(),
                "excludes": self.exclude_entry.get(),
            },
            "search": self.search_entry.get(),
            "sort": self.sort_menu.get(),
        }
        try:
            SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_PATH.write_text(
                json.dumps(settings, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            return str(exc)
        return None

    def _on_close(self):
        error = self._save_settings()
        if error:
            messagebox.showwarning(
                "Settings not saved", f"Could not save settings:\n{error}"
            )
        self._cancel_event.set()
        self._pause_event.clear()
        self._cancel_thumbnail_jobs()
        self._thumbnail_executor.shutdown(wait=False, cancel_futures=True)
        self.destroy()

    @staticmethod
    def _format_eta(seconds: float) -> str:
        remaining = max(0, int(seconds))
        if remaining >= 3600:
            return f"{remaining // 3600}h {(remaining % 3600) // 60}m"
        if remaining >= 60:
            return f"{remaining // 60}m {remaining % 60}s"
        return f"{remaining}s"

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
        if not self._selected_directories[0]:
            return
        options = self._read_filters()
        if options is None:
            return
        directories = [
            path for path in self._selected_directories if path is not None
        ]
        if len(directories) == 2:
            first, second = (path.resolve() for path in directories)
            if first == second or first in second.parents or second in first.parents:
                messagebox.showerror(
                    "Folders overlap",
                    "Choose two different folders that do not contain one another.",
                )
                return

        self._clear_results()
        self._show_placeholder("Preparing scan…")
        self._pause_event.clear()
        self._cancel_event.clear()
        self._set_buttons_scanning(True)

        self.progress_bar.pack(fill="x", padx=16, pady=(4, 12))
        self._set_bar_indeterminate(True)
        self.progress_phase_label.configure(text="STEP 1 OF 3 · SCANNING")
        self.status_label.configure(
            text=(
                "Comparing both folders for cross-folder matches…"
                if len(directories) == 2
                else "Scanning Folder 1 for duplicates…"
            )
        )
        self._progress_phase = None
        self._progress_phase_started = time.monotonic()
        self._progress_phase_start_count = 0

        self._scan_queue = queue.Queue()
        self._scan_thread = threading.Thread(
            target=self._scan_worker,
            args=(self._scan_queue, directories, options, len(directories) == 2),
            daemon=True,
        )
        self._scan_thread.start()
        self.after(100, self._poll_scan_queue)

    def _scan_worker(
        self, q: queue.Queue, directories: list[Path], options: dict,
        cross_directories_only: bool,
    ):
        """Runs find_duplicates() off the main thread. Never touches Tk."""
        def progress(phase, current, total, text):
            q.put(("progress", phase, current, total, text))

        try:
            groups = find_duplicates(
                directories,
                progress_callback=progress,
                cross_directories_only=cross_directories_only,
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

    def _apply_progress(self, phase: str, current: int, total: int, text: str):
        if phase != self._progress_phase:
            self._progress_phase = phase
            self._progress_phase_started = time.monotonic()
            self._progress_phase_start_count = current

        phase_names = {"Scanning": "1 OF 3 · SCANNING",
                       "Sampling": "2 OF 3 · COMPARING SAMPLES",
                       "Verifying": "3 OF 3 · VERIFYING CONTENT"}
        self.progress_phase_label.configure(
            text=f"STEP {phase_names.get(phase, phase.upper())}"
        )

        if phase == "Scanning":
            if not self._bar_indeterminate:
                self._set_bar_indeterminate(True)
            if not self._pause_event.is_set() and not self._cancel_event.is_set():
                self.status_label.configure(text=text)
            return

        if total > 0:
            if self._bar_indeterminate:
                self._set_bar_indeterminate(False)
            fraction = min(1.0, current / total)
            start, end = (0.08, 0.66) if phase == "Sampling" else (0.66, 0.98)
            overall = start + (end - start) * fraction
            self.progress_bar.set(overall)

            elapsed = max(time.monotonic() - self._progress_phase_started, 0.001)
            processed = current - self._progress_phase_start_count
            rate = processed / elapsed
            eta = (total - current) / rate if rate > 0 else None
            rate_text = f" · {rate:.0f} files/s" if rate >= 1 else ""
            eta_text = f" · ETA {self._format_eta(eta)}" if eta is not None else ""
            detail = f"{text} · {int(overall * 100)}%{rate_text}{eta_text}"
            if not self._pause_event.is_set() and not self._cancel_event.is_set():
                self.status_label.configure(text=detail)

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
        self._selected_paths.clear()
        self._set_buttons_scanning(False)
        self.progress_bar.set(1)

        if not groups:
            self.status_label.configure(text="✅  No duplicates found.")
            self._show_placeholder("No duplicates found in the selected folder(s).")
            self.progress_phase_label.configure(text="COMPLETE")
            return

        self._update_summary()
        self.progress_phase_label.configure(text="COMPLETE")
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
        self.progress_phase_label.configure(text="CANCELLED")
        self.status_label.configure(text="Scan cancelled.")

    # ── Results rendering ─────────────────────────────────────────────────────

    def _render_results(self):
        """Filter, sort, then draw the first page of groups."""
        self._apply_result_view()

    def _schedule_search_update(self, _event=None):
        if self._search_after_id is not None:
            self.after_cancel(self._search_after_id)
        self._search_after_id = self.after(250, self._apply_result_view)

    def _apply_result_view(self, _event=None):
        """Apply the current name/path search and sort order."""
        self._search_after_id = None
        query = self.search_entry.get().strip().casefold()
        indices = [
            index for index, group in enumerate(self._duplicate_groups)
            if not query or any(
                query in str(path).casefold() for path in group
            )
        ]
        sort_mode = self.sort_menu.get()
        if sort_mode == "Most copies":
            indices.sort(
                key=lambda index: len(self._duplicate_groups[index]),
                reverse=True,
            )
        elif sort_mode == "Name A–Z":
            indices.sort(
                key=lambda index: min(
                    path.name.casefold()
                    for path in self._duplicate_groups[index]
                )
            )
        else:
            indices.sort(
                key=lambda index: _safe_size(self._duplicate_groups[index][0])
                * (len(self._duplicate_groups[index]) - 1),
                reverse=True,
            )

        self._visible_group_indices = indices
        self._view_generation += 1
        self._cancel_thumbnail_jobs()
        self._clear_scroll()
        self._checkbox_map.clear()
        self._group_boxes.clear()
        self._thumbnail_labels.clear()
        self._thumbnail_refs.clear()
        self._rendered = 0
        self._render_batch()
        if self._duplicate_groups and not indices:
            self._show_placeholder("No duplicate groups match this search.")

    def _render_batch(self):
        """Draw the next RENDER_BATCH groups plus a 'Show more' button if needed."""
        if self._more_btn is not None:
            self._more_btn.destroy()
            self._more_btn = None

        groups = self._visible_group_indices
        end = min(self._rendered + RENDER_BATCH, len(groups))
        for visible_index in range(self._rendered, end):
            group_index = groups[visible_index]
            self._render_group(
                group_index,
                self._duplicate_groups[group_index],
                visible_index + 1,
            )
        self._rendered = end

        remaining = len(groups) - end
        if remaining > 0:
            self._more_btn = ctk.CTkButton(
                self.scroll_frame,
                text=f"Show more…  ({remaining} more group(s))",
                command=self._render_batch,
                fg_color="#3a4a5c", hover_color="#4a6080",
                corner_radius=10,
            )
            self._more_btn.pack(pady=12)

    def _render_group(self, gi: int, group: list[Path], display_index: int):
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
        group_frame = ctk.CTkFrame(
            self.scroll_frame, corner_radius=13,
            fg_color=("#f5f7fb", "#222a36"),
        )
        group_frame.pack(fill="x", padx=4, pady=(8, 0))

        _configure_result_columns(group_frame)

        header_frame = ctk.CTkFrame(group_frame, fg_color="transparent")
        header_frame.grid(
            row=0, column=0, columnspan=6, sticky="ew", padx=10, pady=(8, 2)
        )
        preview_path = next(
            (
                path for path in group
                if path.suffix.lower() in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS
            ),
            group[0],
        )
        preview_suffix = preview_path.suffix.lower()
        thumbnail_text = (
            "VIDEO" if preview_suffix in VIDEO_EXTENSIONS
            else "IMAGE" if preview_suffix in IMAGE_EXTENSIONS
            else "FILE"
        )
        if thumbnail_text == "VIDEO" and cv2 is None:
            thumbnail_text = "VIDEO\nInstall OpenCV"
        thumbnail_label = ctk.CTkLabel(
            header_frame, text=thumbnail_text, width=100, height=72,
            corner_radius=9, fg_color=("#e6ebf3", "#303a49"),
            text_color=TEXT_SECONDARY, font=("Segoe UI", 9, "bold"),
            cursor="hand2",
        )
        thumbnail_label.pack(side="left", padx=(0, 12))
        thumbnail_label.bind(
            "<Button-1>", lambda _event, p=preview_path: open_with_system_viewer(p)
        )
        self._thumbnail_labels[gi] = thumbnail_label

        ctk.CTkLabel(
            header_frame,
            text=(
                f"Group {display_index}  ·  {format_size(file_size)} each"
                f"  ({len(group)} identical files)"
            ),
            font=("Segoe UI", 12, "bold"), anchor="w",
        ).pack(side="left", fill="x", expand=True)

        ctk.CTkFrame(group_frame, height=1, fg_color="gray40").grid(
            row=1, column=0, columnspan=6, sticky="ew", padx=10
        )
        self._request_thumbnail(gi, preview_path)

        # ── File rows ─────────────────────────────────────────────────────────
        for row_idx, (file_path, size_bytes, mtime) in enumerate(file_meta):
            base_row  = row_idx * 2 + 2
            row_color = ROW_COLORS[row_idx % 2]

            row_frame = ctk.CTkFrame(group_frame, fg_color=row_color, corner_radius=4)
            row_frame.grid(
                row=base_row, column=0, columnspan=6,
                sticky="ew", padx=6, pady=(2, 0),
            )
            _configure_result_columns(row_frame)

            # Col 0 — Checkbox
            cb = ctk.CTkCheckBox(
                row_frame, text="", width=28, hover_color=row_color,
                command=lambda p=file_path: self._toggle_path_selection(p),
            )
            cb.grid(row=0, column=0, padx=(8, 4), pady=8, sticky="w")
            if file_path in self._selected_paths:
                cb.select()
            self._checkbox_map[cb] = Row(file_path, mtime, gi)
            self._group_boxes[gi].append(cb)

            # Col 1 — File name (BiDi-corrected; amber if oldest copy)
            is_rtl       = has_rtl_chars(file_path.name) or has_rtl_chars(
                str(file_path.parent)
            )
            display_name = display_filename(file_path.name)
            name_color   = (
                TEXT_WARN
                if (mtime == mtime_min and mtime_min != mtime_max)
                else TEXT_PRIMARY
            )
            ctk.CTkLabel(
                row_frame, text=display_name, text_color=name_color,
                fg_color="transparent", font=("", 12, "bold"),
                anchor="e" if is_rtl else "w", wraplength=260,
                width=COL_CELL_WIDTHS[1],
            ).grid(row=0, column=1, padx=(0, 8), pady=8, sticky="ew")

            # Col 2 — Parent path (BiDi-corrected)
            ctk.CTkLabel(
                row_frame, text=display_path(file_path.parent),
                text_color=TEXT_SECONDARY, fg_color="transparent",
                font=("", 11), anchor="e" if is_rtl else "w", wraplength=280,
                width=COL_CELL_WIDTHS[2],
            ).grid(row=0, column=2, padx=(0, 8), pady=8, sticky="ew")

            # Col 3 — File size
            ctk.CTkLabel(
                row_frame, text=format_size(size_bytes), text_color=TEXT_ACCENT,
                fg_color="transparent", font=("", 11), anchor="center",
                width=COL_CELL_WIDTHS[3],
            ).grid(row=0, column=3, padx=(0, 8), pady=8, sticky="ew")

            # Col 4 — Last modified date
            ctk.CTkLabel(
                row_frame, text=format_date(mtime) if mtime else "—",
                text_color=TEXT_SECONDARY, fg_color="transparent",
                font=("", 11), anchor="w", width=COL_CELL_WIDTHS[4],
            ).grid(row=0, column=4, padx=(0, 8), pady=8, sticky="ew")

            # Col 5 — Preview button
            actions = ctk.CTkFrame(
                row_frame, fg_color="transparent", width=COL_CELL_WIDTHS[5],
            )
            actions.grid(row=0, column=5, padx=(0, 6), pady=6, sticky="e")
            ctk.CTkButton(
                actions, text="Preview", width=62, height=28,
                fg_color="#3a4a5c", hover_color="#4a6080",
                command=lambda p=file_path: open_with_system_viewer(p),
            ).pack(side="left", padx=(0, 4))
            ctk.CTkButton(
                actions, text="Folder", width=58, height=28,
                fg_color=("#e2e8f0", "#303a49"),
                text_color=("#344054", "#e7edf5"),
                hover_color=("#d5dde8", "#3b485a"),
                command=lambda p=file_path: reveal_in_file_manager(p),
            ).pack(side="left")

        # Bottom spacer
        ctk.CTkFrame(group_frame, height=6, fg_color="transparent").grid(
            row=len(file_meta) * 2 + 2, column=0, columnspan=6
        )

    def _request_thumbnail(self, group_index: int, file_path: Path):
        suffix = file_path.suffix.lower()
        if suffix not in IMAGE_EXTENSIONS and suffix not in VIDEO_EXTENSIONS:
            return
        if suffix in VIDEO_EXTENSIONS and cv2 is None:
            return

        generation = self._view_generation
        future = self._thumbnail_executor.submit(_make_thumbnail, file_path)
        with self._thumbnail_lock:
            self._thumbnail_futures.add(future)
        self._pending_thumbnails += 1

        def finish_thumbnail(done):
            try:
                thumbnail = done.result()
            except Exception:
                thumbnail = None
            with self._thumbnail_lock:
                self._thumbnail_futures.discard(done)
            self._thumbnail_results.put((generation, group_index, thumbnail))

        future.add_done_callback(finish_thumbnail)
        if not self._thumbnail_polling:
            self._thumbnail_polling = True
            self.after(100, self._poll_thumbnail_results)

    def _poll_thumbnail_results(self):
        while True:
            try:
                generation, group_index, thumbnail = (
                    self._thumbnail_results.get_nowait()
                )
            except queue.Empty:
                break

            self._pending_thumbnails = max(0, self._pending_thumbnails - 1)
            label = self._thumbnail_labels.get(group_index)
            if generation != self._view_generation or label is None or thumbnail is None:
                continue
            image = ctk.CTkImage(
                light_image=thumbnail, dark_image=thumbnail,
                size=THUMBNAIL_SIZE,
            )
            self._thumbnail_refs[group_index] = image
            label.configure(image=image, text="")

        if self._pending_thumbnails:
            self.after(100, self._poll_thumbnail_results)
        else:
            self._thumbnail_polling = False

    def _cancel_thumbnail_jobs(self):
        with self._thumbnail_lock:
            pending = tuple(self._thumbnail_futures)
        for future in pending:
            future.cancel()

    def _toggle_path_selection(self, file_path: Path):
        checkbox = next(
            (
                cb for cb, row in self._checkbox_map.items()
                if row.path == file_path
            ),
            None,
        )
        if checkbox is not None and checkbox.get():
            self._selected_paths.add(file_path)
        else:
            self._selected_paths.discard(file_path)
        self._update_action_buttons()

    # ── Selection actions ─────────────────────────────────────────────────────

    def _clear_selection(self):
        """Uncheck every checkbox."""
        self._selected_paths.clear()
        for cb in self._checkbox_map:
            cb.deselect()
        self._update_action_buttons()

    def _select_older(self):
        """Check the older copies in each group; keep the newest."""
        self._smart_select(keep="newest")

    def _select_newer(self):
        """Check the newer copies in each group; keep the oldest."""
        self._smart_select(keep="oldest")

    def _smart_select(self, keep: str):
        """
        In every result group, check all files except one keeper.

        keep='newest' → keeper is the file with the highest mtime.
        keep='oldest' → keeper is the file with the lowest mtime.
        On a tie the first file in the group is kept, so exactly one copy
        always stays unchecked.
        """
        self._selected_paths.clear()
        for group_index in self._visible_group_indices:
            group = self._duplicate_groups[group_index]
            timed_paths = []
            for path in group:
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    mtime = 0.0
                timed_paths.append((mtime, str(path).casefold(), path))
            if not timed_paths:
                continue
            target_time = (
                max(item[0] for item in timed_paths)
                if keep == "newest"
                else min(item[0] for item in timed_paths)
            )
            keeper = min(
                (item for item in timed_paths if item[0] == target_time),
                key=lambda item: item[1],
            )[2]
            self._selected_paths.update(path for path in group if path != keeper)

        self._sync_rendered_selection()
        self._update_action_buttons()

    def _sync_rendered_selection(self):
        for checkbox, row in self._checkbox_map.items():
            if row.path in self._selected_paths:
                checkbox.select()
            else:
                checkbox.deselect()

    def _update_action_buttons(self):
        has_results = bool(self._duplicate_groups)
        has_selection = bool(self._selected_paths)
        self.clear_btn.configure(
            state="normal" if has_selection else "disabled"
        )
        self.delete_btn.configure(
            state="normal" if has_selection and TRASH_AVAILABLE else "disabled"
        )
        for button in (self.select_older_btn, self.select_newer_btn):
            button.configure(state="normal" if has_results else "disabled")
        if has_results:
            self._update_summary()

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

        if not self._selected_paths:
            messagebox.showinfo(
                "Nothing Selected",
                "Please check at least one file to send to Trash.",
            )
            return

        # Safety: at least one copy of every group must stay.
        group_paths = {
            index: set(group)
            for index, group in enumerate(self._duplicate_groups)
        }
        unsafe = sorted(
            index for index, group in group_paths.items()
            if group and group.issubset(self._selected_paths)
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

        checked_paths = sorted(self._selected_paths, key=lambda path: str(path).casefold())
        total_bytes = sum(_safe_size(path) for path in checked_paths)
        confirm = messagebox.askyesno(
            "Confirm",
            f"Send {len(checked_paths)} file(s) ({format_size(total_bytes)}) "
            "to the Recycle Bin / Trash?\n\n"
            "You can restore them from Trash if needed.",
        )
        if not confirm:
            return

        trashed: list[Path] = []
        failed: list[tuple[Path, str]] = []
        for path in checked_paths:
            try:
                send2trash(str(path))
                trashed.append(path)
            except Exception as exc:
                failed.append((path, str(exc)))

        msg = [f"✅ Sent {len(trashed)} file(s) to Trash."]
        if failed:
            lines = "\n".join(f"  • {p.name}: {r}" for p, r in failed)
            msg.append(f"\n⚠️ Failed ({len(failed)}):\n{lines}")
        messagebox.showinfo("Done", "\n".join(msg))

        self._remove_trashed(trashed)

    def _remove_trashed(self, trashed: list[Path]):
        """Drop trashed files from the results and redraw — no re-scan needed."""
        gone = set(trashed)
        self._selected_paths.difference_update(gone)
        new_groups: list[list[Path]] = []
        for group in self._duplicate_groups:
            remaining = [p for p in group if p not in gone]
            if len(remaining) > 1:
                new_groups.append(remaining)
        self._duplicate_groups = new_groups
        if not new_groups:
            self.summary_label.configure(text="")
            self._show_placeholder("No duplicates left. 🎉")
            self.status_label.configure(text="All duplicates handled.")
            self._update_action_buttons()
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
                + (
                    f"  ·  {len(self._selected_paths)} selected"
                    if self._selected_paths else ""
                )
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
        self._visible_group_indices = []
        self._selected_paths.clear()
        self._checkbox_map.clear()
        self._group_boxes.clear()
        self._thumbnail_labels.clear()
        self._thumbnail_refs.clear()
        self._rendered = 0
        self._view_generation += 1
        self._cancel_thumbnail_jobs()
        self.summary_label.configure(text="")
        self._update_action_buttons()
        self._show_placeholder(
            "Choose a folder, then start a scan."
        )

    def _set_buttons_scanning(self, scanning: bool):
        self.scan_btn.configure(
            state=(
                "disabled"
                if scanning or not self._selected_directories[0]
                else "normal"
            )
        )
        for button in self.folder_buttons:
            button.configure(state="disabled" if scanning else "normal")
        for entry in self.filter_entries:
            entry.configure(state="disabled" if scanning else "normal")
        self.pause_btn.configure(state="normal" if scanning else "disabled")
        self.cancel_btn.configure(state="normal" if scanning else "disabled")
        if not scanning:
            self.pause_btn.configure(text="Pause")
            self._pause_event.clear()
        self._update_action_buttons()

    def _toggle_pause(self):
        if self._pause_event.is_set():
            self._pause_event.clear()
            self.pause_btn.configure(text="Pause")
            self.status_label.configure(text="Resuming scan…")
        else:
            self._pause_event.set()
            self.pause_btn.configure(text="Resume")
            self.status_label.configure(text="Scan paused.")

    def _cancel_scan(self):
        if self._cancel_event.is_set():
            return
        self._cancel_event.set()
        self._pause_event.clear()
        self.status_label.configure(text="Cancelling scan…")

# ──────────────────────────────────────────────────────────────────────────────
# Entry point
# ──────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = DuplicateFinderApp()
    app.mainloop()
