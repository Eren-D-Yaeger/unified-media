"""Offscreen Qt smoke test.

Creates a QApplication and a QMainWindow, shows it, spins the event loop briefly,
then exits. Prints OK + version on success.

Run with the project venv:
    set QT_QPA_PLATFORM=offscreen
    .venv\\Scripts\\python.exe scripts\\smoke_qt.py

Exits 0 on success, non-zero on failure.
"""

from __future__ import annotations

import os
import sys

# Must be set before PySide6 is imported.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def main() -> int:
    print(f"QT_QPA_PLATFORM={os.environ.get('QT_QPA_PLATFORM')}")

    from PySide6.QtCore import QTimer, __version__ as qt_core_version
    from PySide6.QtWidgets import QApplication, QMainWindow, QWidget

    print(f"PySide6.__version__={qt_core_version}")

    app = QApplication.instance() or QApplication(sys.argv)
    print(f"QApplication created (platform={app.platformName()})")

    window = QMainWindow()
    window.setWindowTitle("UnifiedMedia Qt smoke test")
    window.resize(640, 360)
    window.setCentralWidget(QWidget())
    window.show()
    print(f"QMainWindow.show() called; isVisible={window.isVisible()}")

    # Let the event loop process pending events without blocking forever.
    QTimer.singleShot(150, app.quit)
    app.exec()

    window.close()
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
