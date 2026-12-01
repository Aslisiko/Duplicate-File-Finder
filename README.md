# Duplicate File Finder v2.3 🚀

A powerful and fast tool to find and manage duplicate files, optimized for large media libraries (Videos & RAW photos). This app features a smart three-pass hashing system to handle GB-sized files in seconds and includes full Hebrew (RTL) support.

See [CHANGELOG.txt](./CHANGELOG.txt) for the version history.

---

## Features ✨
* **Smart Hashing:** Uses a three-pass system (Size -> Sample -> Full MD5) to avoid unnecessary reading of large files.
* **Hebrew Support:** Full BiDi and RTL support for filenames and interface.
* **Safety First:** Files are moved to the system Trash instead of permanent deletion.
* **Smart Selection:** Automatically select older or newer copies for quick cleanup.
* **Media Thumbnails:** Load one image or video thumbnail per duplicate group; click the thumbnail or Preview to open the file.
* **Show in Folder:** Open the containing folder beside each file's Preview action.
* **Two-Folder Comparison:** Select a second folder to find matches spanning both folders; leave it empty to scan within the first folder.
* **Pause and Cancel:** Pause or cancel a running scan from the action bar.
* **Saved Preferences:** Remember folders, filters, search text, and sort order locally.
* **Search and Sort:** Find results by name/path and sort by space, copy count, or name.
* **Modern Scan Filters:** Clearly labeled extension, size, and folder-exclusion fields with always-visible hints.
* **Modern Interface:** Sidebar controls, rounded cards, and system light/dark appearance.

## What's New in v2.3

* Give each scan filter a persistent label and visible guidance, even while the field is focused.
* Group optional filters in a compact card with examples for extensions, file sizes, and excluded folders.

## What's New in v2.2

* Compare two folder trees and show only duplicate groups with copies in both.
* Keep Hebrew and Arabic filenames, extensions, and paths in a consistent visual order.
* Show scan phases, percentage, processing rate, ETA, and current file.
* Display image thumbnails with Pillow. Video frame thumbnails are optional and require OpenCV:
  ```bash
  pip install opencv-python-headless
  ```
  Without OpenCV, videos still open in the system player and show a fallback tile.
* Keep at least one copy in every group when moving files to Trash.

Settings are stored locally in the user's application data folder.

---

## Installation & Setup 🛠️

Use a virtual environment to install and run the application.

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python main.py
```

### Linux / macOS

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python main.py
```

Video thumbnails are optional. To enable them, install OpenCV in the active environment:

```bash
pip install opencv-python-headless
```

If OpenCV is not installed, video files can still be opened with the system player.

License 📜
Distributed under the MIT License. See LICENSE for more information.

Developed by Asaf - Feel free to contribute or report issues!
