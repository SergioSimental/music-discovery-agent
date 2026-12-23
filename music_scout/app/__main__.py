"""Start the Music Scout window:   python -m music_scout.app   (or python scout_app.py)
Test mode, with its own data and sign-in:   python -m music_scout.app --test
Straight into the tray, without a window (how it starts at login):   python -m music_scout.app --tray

Used by the installer and uninstaller (packaging/installer.iss), not by people:
  --quit                             ask a running Music Scout (Live and Test) to quit, and wait until it has
  --uninstall-cleanup [--delete-data]  remove start at login and the saved sign-ins (and the data); see uninstall.py
  --version                          print the version
  --self-check                       check the app can start (Qt, its own files, the password store); the build
                                     runs this on the packaged app. Exit code 0 when everything is there"""
from __future__ import annotations

import sys
import time

QUIT_WAIT_S = 20   # a run in progress stops after the artist it's on


def set_app_id(test: bool, frozen: bool = getattr(sys, "frozen", False), platform: str = sys.platform) -> str | None:
    """The installed app on Windows: group its windows and notifications under Music Scout's own name (the
    installer gives the Start menu shortcut the same id). From source, Windows keeps calling it Python, so it's
    left alone there. Returns the id set, if any."""
    from ..version import APP_USER_MODEL_ID, APP_USER_MODEL_ID_TEST
    if not (frozen and platform == "win32"):
        return None
    app_id = APP_USER_MODEL_ID_TEST if test else APP_USER_MODEL_ID
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except (OSError, AttributeError):
        return None
    return app_id


def quit_running(wait_s: float = QUIT_WAIT_S) -> int:
    """--quit: the installer is about to replace or remove Music Scout's files."""
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtNetwork import QLocalSocket
    from .instance import QUIT, server_name, tell_running
    app = QCoreApplication.instance() or QCoreApplication([])   # noqa: F841 - the sockets need one
    names = [n for n in (server_name(False), server_name(True)) if tell_running(n, QUIT)]
    end = time.monotonic() + wait_s
    while names and time.monotonic() < end:
        time.sleep(0.25)
        still = []
        for n in names:
            probe = QLocalSocket()
            probe.connectToServer(n)
            if probe.waitForConnected(300):
                probe.abort()
                still.append(n)
        names = still
    return 0 if not names else 1


def self_check() -> int:
    """For the build: everything the packaged app needs at start is in the bundle. Opens no window."""
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    problems = []
    try:
        from PySide6.QtWidgets import QApplication
        from PySide6.QtNetwork import QLocalServer  # noqa: F401 - one copy at a time needs it
        app = QApplication.instance() or QApplication(["music-scout-self-check"])  # noqa: F841
        from .tray import app_icon
        if app_icon().isNull():
            problems.append("the icon couldn't be drawn")
    except Exception as e:  # noqa: BLE001
        problems.append(f"Qt: {type(e).__name__}: {e}")
    try:
        from .wizard import IMAGES, load_text
        if not load_text().get("steps"):
            problems.append("the setup wizard's text is missing")
        if not IMAGES.is_dir():
            problems.append("the setup wizard's images folder is missing")
    except Exception as e:  # noqa: BLE001
        problems.append(f"setup wizard: {type(e).__name__}: {e}")
    try:
        import keyring  # noqa: F401
        from ..vault import _keyring
        if sys.platform in ("win32", "darwin") and _keyring() is None:
            store = "Windows Credential Manager" if sys.platform == "win32" else "The Mac's Keychain"
            problems.append(f"{store} couldn't be reached through keyring")
    except Exception as e:  # noqa: BLE001
        problems.append(f"keyring: {type(e).__name__}: {e}")
    for p in problems:
        print(p, file=sys.stderr)
    return 1 if problems else 0


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv[1:])
    if "--self-check" in args:
        return self_check()
    if "--version" in args:
        from ..version import VERSION
        print(VERSION)
        return 0
    if "--uninstall-cleanup" in args:
        from ..uninstall import main as cleanup_main
        return cleanup_main(args)
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        print("The app window needs PySide6. Install it with:  pip install -r requirements.txt", file=sys.stderr)
        return 1
    if "--quit" in args:
        return quit_running()
    from dotenv import load_dotenv

    from .. import testmode
    from ..paths import MoveFailed, Paths, default_home, migrate_from_project
    from .job import AppContext, project_root
    from .window import MainWindow

    test = testmode.wants_test(args)
    set_app_id(test)
    to_tray = "--tray" in args
    qt_args = [a for a in (sys.argv if argv is None else argv) if a not in ("--test", "--tray")]
    from . import mac
    app = QApplication.instance() or mac.ScoutApp(qt_args)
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
    from ..version import VERSION
    app.setApplicationVersion(VERSION)
    from .tray import GREEN, TEST as TEST_FILL, WINDOW_SIZES, app_icon
    app.setWindowIcon(app_icon(TEST_FILL if test else GREEN, sizes=WINDOW_SIZES))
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
    here = mac.bundle()
    if problem is None and here is not None and mac.temporary_place(here):
        problem = mac.MOVE_FIRST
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
        if what == "quit":   # the installer is updating or removing Music Scout
            if "main" in windows:
                windows["main"].quit_now()
            else:
                app.quit()
            return
        if what != "show":
            return   # a start at login while Music Scout already runs: leave it be
        if "main" in windows:
            windows["main"].open_window()
        elif "wizard" in windows:
            windows["wizard"].show()
            windows["wizard"].raise_()
            windows["wizard"].activateWindow()

    instance.asked.connect(asked)
    leaving = []   # Cmd+Q in the setup wizard: closing it mustn't open the main window

    def on_quit() -> bool:
        if "main" in windows:
            return mac.may_quit(windows["main"])
        leaving.append(True)
        return True

    if mac.MAC:
        app.on_quit = on_quit
        app.applicationStateChanged.connect(
            mac.DockClicks(lambda: windows.get("main"), started_hidden=to_tray and not needs_setup(ctx)))

    if needs_setup(ctx):
        # First launch: the setup wizard. Closing it (finished or not) opens the main window; setup can be
        # run again from Settings.
        def wizard_closed(finished: bool) -> None:
            windows.pop("wizard", None)
            if not leaving:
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
