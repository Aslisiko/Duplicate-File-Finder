import tempfile
import threading
import unittest
from pathlib import Path

from PIL import Image

from main import (
    ScanCancelled,
    _make_thumbnail,
    display_filename,
    find_duplicates,
)


class FindDuplicatesTests(unittest.TestCase):
    def test_rtl_filename_keeps_extension_at_the_end(self):
        display_name = display_filename("צילום.docx")

        self.assertTrue(display_name.endswith("\u200e.docx"))

    def test_two_folder_comparison_returns_only_cross_folder_matches(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            first = base / "first"
            second = base / "second"
            first.mkdir()
            second.mkdir()
            content = b"same content"
            (first / "one.bin").write_bytes(content)
            (first / "two.bin").write_bytes(content)
            (second / "different.bin").write_bytes(b"other content")

            self.assertEqual(
                find_duplicates([first, second], cross_directories_only=True),
                [],
            )

            (second / "copy.bin").write_bytes(content)
            groups = find_duplicates([first, second], cross_directories_only=True)

            self.assertEqual(len(groups), 1)
            self.assertEqual(len(groups[0]), 3)

    def test_single_folder_scan_still_finds_internal_duplicates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "one.bin").write_bytes(b"identical")
            (root / "two.bin").write_bytes(b"identical")

            groups = find_duplicates(root)

            self.assertEqual(len(groups), 1)
            self.assertEqual(len(groups[0]), 2)

    def test_scan_honors_cancel_before_traversal(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            cancel_event = threading.Event()
            cancel_event.set()

            with self.assertRaises(ScanCancelled):
                find_duplicates(Path(temp_dir), cancel_event=cancel_event)

    def test_scan_honors_cancel_during_full_hashing(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            content = b"x" * 1_100_000
            (root / "one.bin").write_bytes(content)
            (root / "two.bin").write_bytes(content)
            cancel_event = threading.Event()

            def cancel_when_verifying(phase, *_):
                if phase == "Verifying":
                    cancel_event.set()

            with self.assertRaises(ScanCancelled):
                find_duplicates(
                    root,
                    progress_callback=cancel_when_verifying,
                    cancel_event=cancel_event,
                )

    def test_scan_reports_sample_and_verification_phases(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            content = b"v2.2 content " * 2_000
            (root / "one.bin").write_bytes(content)
            (root / "two.bin").write_bytes(content)
            phases = []

            find_duplicates(root, progress_callback=lambda phase, *_: phases.append(phase))

            self.assertIn("Sampling", phases)
            self.assertIn("Verifying", phases)

    def test_image_thumbnail_is_resized(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "preview.png"
            Image.new("RGB", (640, 360), color="blue").save(image_path)

            thumbnail = _make_thumbnail(image_path)

            self.assertIsNotNone(thumbnail)
            self.assertLessEqual(thumbnail.width, 100)
            self.assertLessEqual(thumbnail.height, 72)


if __name__ == "__main__":
    unittest.main()
