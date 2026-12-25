import tempfile
import threading
import unittest
from pathlib import Path

from scanner import DriveScanner, classify_file, format_size, is_protected_path


class TestScanner(unittest.TestCase):
    def test_format_size(self) -> None:
        self.assertEqual(format_size(512), "512 B")
        self.assertEqual(format_size(2048), "2.00 KB")
        self.assertEqual(format_size(5 * 1024 * 1024), "5.00 MB")

    def test_protected_paths(self) -> None:
        self.assertTrue(is_protected_path(r"C:\Windows\System32"))
        self.assertTrue(is_protected_path(r"c:\windows\system32\drivers\etc\hosts"))
        self.assertTrue(is_protected_path(r"C:\Program Files\Git"))
        self.assertFalse(is_protected_path(r"C:\Users\Sumit\AppData\Local\Temp"))

    def test_classify_file(self) -> None:
        tmp_res = classify_file(r"C:\Temp\a.tmp", "a.tmp", 100)
        self.assertEqual((tmp_res[0], tmp_res[2]), ("Temp & Cache", "Safe"))

        log_res = classify_file(r"C:\Users\Sumit\app.log", "app.log", 100)
        self.assertEqual((log_res[0], log_res[2]), ("Logs & Dumps", "Safe"))

        inst_res = classify_file(r"C:\Users\Sumit\Downloads\setup.msi", "setup.msi", 100)
        self.assertEqual((inst_res[0], inst_res[2]), ("Installers", "Review"))

        large_res = classify_file(r"C:\Users\Sumit\video.mp4", "video.mp4", 200 * 1024 * 1024)
        self.assertEqual((large_res[0], large_res[2]), ("Large Files", "Review"))

        prot_res = classify_file(r"C:\Windows\System32\kernel32.dll", "kernel32.dll", 100)
        self.assertEqual((prot_res[0], prot_res[2]), ("Protected", "Caution"))

        self.assertIsNone(classify_file(r"C:\Users\Sumit\notes.txt", "notes.txt", 128))

    def test_drive_scanner_finds_unnecessary_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            junk = root / "scratch.tmp"
            keep = root / "important.txt"
            cache_dir = root / "__pycache__"
            cache_dir.mkdir()
            cached = cache_dir / "mod.pyc"

            junk.write_bytes(b"tempdata")
            keep.write_bytes(b"important")
            cached.write_bytes(b"bytecode")

            scanner = DriveScanner(root_path=str(root), large_file_mb=50)
            results, stats = scanner.scan(cancel_event=threading.Event())

            found_names = {item.name for item in results}
            self.assertIn("scratch.tmp", found_names)
            self.assertIn("mod.pyc", found_names)
            self.assertNotIn("important.txt", found_names)
            self.assertEqual(stats.flagged_count, 2)
            # Verify scan-only: files still exist
            self.assertTrue(junk.exists())
            self.assertTrue(keep.exists())
            self.assertTrue(cached.exists())


if __name__ == "__main__":
    unittest.main()
