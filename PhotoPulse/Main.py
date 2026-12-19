"""PhotoPulse — offline photo / video triage for multi-drive libraries.

Run:  python Main.py [--db PATH]
Qt is imported inside main() so thumbnail worker processes (spawned by
ProcessPoolExecutor on Windows) stay lightweight.
"""
from __future__ import annotations

import argparse
import multiprocessing
import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PhotoPulse")
    parser.add_argument("--db", help="SQLite database path (default %%APPDATA%%\\PhotoPulse\\photopulse.db)")
    args = parser.parse_args(argv)

    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    from PySide6.QtWidgets import QApplication

    from DB import PhotoDB
    from UI.MainWindow import MainWindow

    app = QApplication(sys.argv[:1])
    app.setApplicationName("PhotoPulse")
    app.setOrganizationName("PhotoPulse")
    app.setStyle("Fusion")  # neutral base so the QSS fully controls the look (no legacy Win95/XP chrome)
    # Light / Dark theme (persisted in QSettings) is applied by MainWindow before it builds any widget

    db = PhotoDB(args.db) if args.db else PhotoDB()
    window = MainWindow(db)
    window.show()
    code = app.exec()
    db.close()
    return code


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
