"""Start the Music Scout window:   python -m music_scout.app   (or python scout_app.py)"""
from __future__ import annotations

import sys


def main(argv=None) -> int:
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        print("The app window needs PySide6. Install it with:  pip install -r requirements.txt", file=sys.stderr)
        return 1
    from dotenv import load_dotenv

    from ..paths import MoveFailed, Paths, default_home, migrate_from_project
    from .job import AppContext, project_root
    from .window import MainWindow

    root = project_root()
    if (root / ".env").exists():
        load_dotenv(root / ".env")   # an existing command-line setup keeps working (it may set MUSIC_SCOUT_HOME)
    paths = Paths(default_home())
    notes = []
    if (root / "scout.py").exists():
        try:
            migrate_from_project(root, paths)
        except MoveFailed as e:
            notes.append(f"Couldn't move your data from {root} to {paths.home} ({e}). Nothing was changed. Check "
                         "there's free space and the folder can be written, then restart Music Scout.")
    try:
        paths.ensure()
    except OSError as e:
        notes.append(f"Couldn't create the Music Scout folder {paths.home} ({e.strerror or e}).")
    app = QApplication(sys.argv if argv is None else argv)
    app.setApplicationName("Music Scout")
    app.setOrganizationName("Music Scout")
    ctx = AppContext.load(paths)
    if ctx.vault.fallback:
        notes.append(f"No system password store was found, so your sign-in is kept in {paths.vault_fallback} "
                     "(readable by your account only).")
    win = MainWindow(ctx, notes)
    win.show()
    code = app.exec()
    paths.protect()
    return code


if __name__ == "__main__":
    sys.exit(main())
