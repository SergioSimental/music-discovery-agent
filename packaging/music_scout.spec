# PyInstaller build of the Music Scout app: a folder holding "Music Scout.exe" and what it needs.
#
#     pyinstaller --noconfirm --clean packaging/music_scout.spec
#
# packaging/build.ps1 runs this (and the tests, and the installer); you don't normally run it by hand.
# Folder mode rather than one .exe: it starts faster and antivirus programs flag it far less often.
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent          # noqa: F821 - SPECPATH is set by PyInstaller
sys.path.insert(0, str(ROOT))
from music_scout.version import VERSION        # noqa: E402

APP = ROOT / "music_scout" / "app"
ICON = Path(SPECPATH) / "music-scout.ico"       # noqa: F821
WINDOWS = sys.platform == "win32"

# Files the app reads at run time, kept at the same place inside the bundle as in the source.
datas = [(str(APP / "wizard_text.json"), "music_scout/app")]
images = APP / "wizard_images"
if images.is_dir():
    datas.append((str(images), "music_scout/app/wizard_images"))

# The password store: keyring finds its backends by name at run time, so name them here.
hidden = ["keyring.backends.Windows", "keyring.backends.macOS", "keyring.backends.SecretService",
          "keyring.backends.fail", "keyring.backends.null", "keyring.backends.chainer"]

# Big parts of Qt and Python the app never uses.
excludes = ["tkinter", "unittest", "pydoc_data", "test", "pytest", "PySide6.QtQml", "PySide6.QtQuick",
            "PySide6.QtWebEngineCore", "PySide6.QtMultimedia", "PySide6.Qt3DCore", "PySide6.QtCharts",
            "PySide6.QtPdf", "PySide6.QtSql", "PySide6.QtTest"]


def version_resource():
    """The Details tab of the .exe's Properties, and the name Windows shows for it."""
    if not WINDOWS:
        return None
    from PyInstaller.utils.win32.versioninfo import (FixedFileInfo, StringFileInfo, StringStruct, StringTable,
                                                     VarFileInfo, VarStruct, VSVersionInfo)
    nums = tuple(int(x) for x in VERSION.split(".")[:3]) + (0,)
    strings = [StringStruct("CompanyName", "Sergio Simental"),
               StringStruct("FileDescription", "Music Scout"),
               StringStruct("FileVersion", VERSION),
               StringStruct("InternalName", "Music Scout"),
               StringStruct("OriginalFilename", "Music Scout.exe"),
               StringStruct("ProductName", "Music Scout"),
               StringStruct("ProductVersion", VERSION)]
    return VSVersionInfo(ffi=FixedFileInfo(filevers=nums, prodvers=nums),
                         kids=[StringFileInfo([StringTable("040904B0", strings)]),
                               VarFileInfo([VarStruct("Translation", [1033, 1200])])])


a = Analysis(                                   # noqa: F821
    [str(ROOT / "scout_app.py")],
    pathex=[str(ROOT)],
    datas=datas,
    hiddenimports=hidden,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)                               # noqa: F821
exe = EXE(                                      # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Music Scout",
    console=False,                              # a window app: no black console window behind it
    icon=str(ICON) if ICON.exists() else None,
    version=version_resource(),
    upx=False,                                  # compressed .exe files are flagged by antivirus more often
)
coll = COLLECT(                                 # noqa: F821
    exe,
    a.binaries,
    a.datas,
    upx=False,
    name="Music Scout",
)
