"""Start the Music Scout window:   python -m music_scout.app   (or python scout_app.py)
Test mode, with its own data and sign-in:   python -m music_scout.app --test"""
from __future__ import annotations

import sys


def main(argv=None) -> int:
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        print("The app window needs PySide6. Install it with:  pip install -r requirements.txt", file=sys.stderr)
        return 1
    from dotenv import load_dotenv

    from .. import testmode
    from ..paths import MoveFailed, Paths, default_home, migrate_from_project
    from .job import AppContext, project_root
    from .window import MainWindow

    args = list(sys.argv[1:] if argv is None else argv[1:])
    test = testmode.wants_test(args)
    root = project_root()
    live = None
    if test:
        paths, live = testmode.start(root)   # .env isn't loaded: Test mode starts from nothing
    else:
        if (root / ".env").exists():
            load_dotenv(root / ".env")   # an existing command-line setup keeps working (it may set MUSIC_SCOUT_HOME)
        paths = Paths(default_home())
    notes = []
    if not test and (root / "scout.py").exists():
        try:
            migrate_from_project(root, paths)
        except MoveFailed as e:
            notes.append(f"Couldn't move your data from {root} to {paths.home} ({e}). Nothing was changed. Check "
                         "there's free space and the folder can be written, then restart Music Scout.")
    try:
        paths.ensure()
    except OSError as e:
        notes.append(f"Couldn't create the Music Scout folder {paths.home} ({e.strerror or e}).")
    qt_args = [a for a in (sys.argv if argv is None else argv) if a != "--test"]
    app = QApplication(qt_args)
    app.setApplicationName("Music Scout (Test)" if test else "Music Scout")
    app.setOrganizationName("Music Scout")
    ctx = AppContext.load(paths, live_home=live)
    if ctx.vault.fallback:
        notes.append(f"No system password store was found, so your sign-in is kept in {paths.vault_fallback} "
                     "(readable by your account only).")
    from .wizard import SetupWizard, needs_setup
    windows = {}

    def open_main(_finished: bool = True) -> None:
        win = MainWindow(ctx, notes)
        windows["main"] = win
        win.show()

    if needs_setup(ctx):
        # First launch: the setup wizard. Closing it (finished or not) opens the main window; setup can be
        # run again from Settings.
        wiz = SetupWizard(ctx, on_close=open_main)
        windows["wizard"] = wiz
        wiz.show()
    else:
        if not ctx.prefs.setup_done:   # set up before the wizard existed: don't ask later either
            ctx.prefs.setup_done = True
            try:
                ctx.prefs.save(paths.app_prefs)
            except OSError:
                pass
        open_main()
    code = app.exec()
    paths.protect()
    return code


if __name__ == "__main__":
    sys.exit(main())
