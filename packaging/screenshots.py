"""Pictures of the app's pages with made-up data, to see how it looks on a system nobody here can sit in front of.

    python packaging/screenshots.py some-folder

The Mac build on GitHub runs this (.github/workflows/mac.yml). It uses the tests' stand-ins: nothing is read from
your Music Scout folder, no sign-in is touched and nothing goes to Spotify.
"""
from __future__ import annotations

import datetime as dt
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ["MUSIC_SCOUT_NO_AUTOSTART"] = "1"
os.environ["MUSIC_SCOUT_NO_UPDATE_CHECK"] = "1"
os.environ["MUSIC_SCOUT_INSTANCE_SUFFIX"] = f"pictures{os.getpid()}"


def main(out: Path) -> int:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from music_scout.app.window import NAV, MainWindow
    from music_scout.app.wizard import SetupWizard
    from music_scout.pipeline import Settings, run
    from music_scout.report import write_report
    from test_app import ctx_for, home
    from test_schedule import FakeTray
    from test_scout import QUIET, FakeMB, FakeSource, FakeSpotify

    out.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    today = dt.date.today()
    made = []

    def settle() -> None:
        for _ in range(20):
            app.processEvents()

    def keep(widget, name: str) -> None:
        settle()
        path = out / f"{name}.png"
        if widget.grab().save(str(path)):
            made.append(path.name)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        paths = home(Path(tmp), "pictures")
        res = run(FakeSpotify(), FakeSource(), FakeMB(), Settings(n_artists=4, tracks_per_artist=2), {}, today, **QUIET)
        write_report(res, paths.reports / f"scout-{today}-preview.md", today, None)
        win = MainWindow(ctx_for(paths), make_tray=FakeTray)
        # Drawn without being put on the screen: GitHub's is smaller than most, and would squeeze the window.
        win.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        win.show()
        win.resize(1280, 820)
        for i, (key, _) in enumerate(NAV, 1):
            win.go(key)
            keep(win, f"{i}-{key}")
        bar = win.pages["settings"].verticalScrollBar()
        bar.setValue(bar.maximum())
        keep(win, "7-settings-end")
        wiz = SetupWizard(ctx_for(home(Path(tmp), "wizard")), on_close=lambda _f: None)
        wiz.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        wiz.show()
        keep(wiz, "8-setup")
        wiz.close()
        win._quitting = True
        win.close()
        settle()
    print(f"{len(made)} pictures in {out}: {', '.join(made)}")
    print(f"Drawn with Qt's {app.platformName()} on {sys.platform}; the interface font is {app.font().family()}.")
    return 0 if made else 1


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "screenshots")))
