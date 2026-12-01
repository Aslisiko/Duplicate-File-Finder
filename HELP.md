# Duplicate File Finder — Help

Version: 2.3
Platform: Linux / Windows (also works on macOS)

## What this app does

This app scans one folder for internal duplicates or compares two folder trees for matching files, then lets you safely send selected duplicates to your system Trash/Recycle Bin.

It uses a fast 3-pass method:
1. Group by file size
2. Compare first 10 KB sample
3. Verify full MD5 hash

---

## Requirements

- Python 3.10+
- Packages:
  - `customtkinter`
  - `send2trash`
  - `Pillow` (image thumbnails)
  - `python-bidi` (optional, for better Hebrew/RTL display)
  - `arabic-reshaper` (optional, for better Hebrew/RTL display)
  - `opencv-python-headless` (optional, for video thumbnails)

Install:

```bash
pip install -r requirements.txt
```

For optional video thumbnails:

```bash
pip install opencv-python-headless
```

---

## Run the program

From the project folder:

```bash
python main.py
```

---

## How to use

1. Choose **Folder 1**. Optionally choose **Folder 2** to compare across both trees.
2. Optionally set filters in **Refine your scan**, below the Scan button. Their labels and hints stay visible while you type:
   - **File extensions:** include only matching types, such as `jpg, png, pdf`.
   - **Minimum size** / **Maximum size:** use values such as `10 MB` or `2 GB`.
   - **Exclude folders:** enter folder names or relative paths, such as `cache, temp`.
3. Click **Scan for duplicates**. Folder 2 comparisons only show matches spanning both folders.
4. Follow scan steps, progress, rate, and ETA; pause or cancel if needed.
5. Review duplicate groups in the results list.
6. Search/sort results, or use **Select older** / **Select newer** to choose copies to remove.
7. Use **Preview** to open a file with its system app, or **Folder** to show its location.
8. Click **Move to Trash** to send selected files to Trash/Recycle Bin.

The app updates results after trashing without rescanning. It refuses to trash every copy in a duplicate group.
Image thumbnails use Pillow; video thumbnails require optional OpenCV.

---

## Interface notes

- **Summary line** shows:
  - Number of duplicate groups
  - Number of duplicate copies
  - Estimated wasted space
- In each group, the **oldest file name is highlighted** (amber color) when dates differ.
- Search and sort apply to all scan results; smart selection covers all visible matches, including groups not yet rendered.
- The last folders and filter/search preferences are saved locally.
- On shorter windows, scroll the sidebar to reach all folder and filter controls.

---

## Safety behavior

- Deletion is **not permanent** when `send2trash` is installed.
- Files are moved to system Trash/Recycle Bin and can usually be restored.
- If `send2trash` is missing, the app shows an error and does not delete.
- The app prevents selecting every copy in the same duplicate group for trashing.

---

## Troubleshooting

### 1) App does not start

- Verify Python and dependencies are installed:

```bash
python --version
pip show customtkinter send2trash
```

### 2) “send2trash not installed” warning

Install it:

```bash
pip install send2trash
```

Restart the app after installation.

### 3) Some files are skipped

The scanner ignores files it cannot access (permission errors, locked files, OS errors).

### 4) Thumbnail or Preview is unavailable

- Linux: requires `xdg-open`
- Windows: uses default file association
- macOS: uses `open`

Make sure your system has a default application for that file type. Video thumbnails also require `opencv-python-headless`.

---

## Tips

- Start scanning a specific subfolder (not your whole disk) for better speed.
- Use **Select Older** for typical cleanup while keeping latest edits.
- Double-check file paths before sending to Trash.

---

## Main file

- Application entry point: `main.py`
