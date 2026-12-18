"""Start the Music Scout window:   python -m music_scout.app   (or python scout_app.py)
Test mode, with its own data and sign-in:   python -m music_scout.app --test
Straight into the tray, without a window (how it starts at login):   python -m music_scout.app --tray"""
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
    to_tray = "--tray" in args
    qt_args = [a for a in (sys.argv if argv is None else argv) if a not in ("--test", "--tray")]
    app = QApplication.instance() or QApplication(qt_args)
    from .instance import SingleInstance, server_name, tell_running
    name = server_name(test)
    if tell_running(name, b"tray" if to_tray else b"show"):
        return 0   # already running: it comes to the front (a login start just leaves it be)
    instance = SingleInstance(name)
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
    app.setApplicationName("Music Scout (Test)" if test else "Music Scout")
    app.setOrganizationName("Music Scout")
    ctx = AppContext.load(paths, live_home=live)
    if ctx.vault.fallback:
        notes.append(f"No system password store was found, so your sign-in is kept in {paths.vault_fallback} "
                     "(readable by your account only).")
    from . import autostart
    from .tray import available as tray_available
    from .wizard import SetupWizard, needs_setup
    windows = {}
    if tray_available():
        app.setQuitOnLastWindowClosed(False)   # closing the window can leave Music Scout in the tray
    problem = autostart.sync(ctx.prefs.start_at_login, test=test)   # follows this copy if it moved
    if problem:
        notes.append(problem)

    def open_main(_finished: bool = True, hidden: bool = False) -> None:
        win = MainWindow(ctx, notes, background=True)
        win.ends_app = True
        windows["main"] = win
        if win.tray is not None:
            win.tray.show()
        if not hidden or win.tray is None:
            win.show()
        win.background.start()

    def asked(what: str) -> None:
        if what != "show":
            return   # a start at login while Music Scout already runs: leave it be
        if "main" in windows:
            windows["main"].open_window()
        elif "wizard" in windows:
            windows["wizard"].show()
            windows["wizard"].raise_()
            windows["wizard"].activateWindow()

    instance.asked.connect(asked)

    if needs_setup(ctx):
        # First launch: the setup wizard. Closing it (finished or not) opens the main window; setup can be
        # run again from Settings.
        def wizard_closed(finished: bool) -> None:
            windows.pop("wizard", None)
            open_main(finished)
        wiz = SetupWizard(ctx, on_close=wizard_closed)
        windows["wizard"] = wiz
        wiz.show()
    else:
        if not ctx.prefs.setup_done:   # set up before the wizard existed: don't ask later either
            ctx.prefs.setup_done = True
            try:
                ctx.prefs.save(paths.app_prefs)
            except OSError:
                pass
        open_main(hidden=to_tray)
    code = app.exec()
    instance.close()
    paths.protect()
    return code


if __name__ == "__main__":
    sys.exit(main())
