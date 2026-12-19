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


def loadStyleSheet() -> str:
    path = APP_DIR / "UI" / "Theme.qss"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PhotoPulse")
    parser.add_argument("--db", help="SQLite database path (default %%APPDATA%%\\PhotoPulse\\photopulse.db)")
    args = parser.parse_args(argv)

    os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "1")
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication

    from DB import PhotoDB
    from UI.MainWindow import MainWindow

    app = QApplication(sys.argv[:1])
    app.setApplicationName("PhotoPulse")
    app.setOrganizationName("PhotoPulse")
    app.setStyle("Fusion")  # neutral base so the QSS fully controls the look (no legacy Win95/XP chrome)
    palette = QPalette()
    for role, color in ((QPalette.Window, "#101318"), (QPalette.Base, "#101318"), (QPalette.AlternateBase, "#12161c"),
                        (QPalette.Text, "#d7dce4"), (QPalette.WindowText, "#d7dce4"), (QPalette.Button, "#1d232d"),
                        (QPalette.ButtonText, "#d7dce4"), (QPalette.Highlight, "#24406e"),
                        (QPalette.HighlightedText, "#ffffff"), (QPalette.ToolTipBase, "#1d232d"),
                        (QPalette.ToolTipText, "#d7dce4"), (QPalette.PlaceholderText, "#5a6474")):
        palette.setColor(role, QColor(color))
    app.setPalette(palette)
    app.setStyleSheet(loadStyleSheet())

    db = PhotoDB(args.db) if args.db else PhotoDB()
    window = MainWindow(db)
    window.show()
    code = app.exec()
    db.close()
    return code


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
