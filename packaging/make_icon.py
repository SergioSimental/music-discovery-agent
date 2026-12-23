"""Write packaging/music-scout.ico (on a Mac, music-scout.icns) from the icon the app draws (music_scout/app/tray.py), so the installed
app, its shortcuts and the installer all show the same picture as the tray.

    python packaging/make_icon.py

The build runs this every time, so the file never falls behind the drawing. Each size is stored as PNG inside
the .ico, which Windows has read since Vista; .icns files hold PNGs too.
"""
from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "music-scout.ico"
OUT_MAC = HERE / "music-scout.icns"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
# Which size goes under which name in an .icns: 128, 256, 512 and 1024 pixels, then the doubled ("@2x") 16, 32,
# 128 and 256 for sharp screens.
ICNS = ((b"ic07", 128), (b"ic08", 256), (b"ic09", 512), (b"ic10", 1024),
        (b"ic11", 32), (b"ic12", 64), (b"ic13", 256), (b"ic14", 512))


def ico_bytes(pngs: list[tuple[int, bytes]]) -> bytes:
    """An .ico file holding these (size, PNG data) images."""
    head = struct.pack("<HHH", 0, 1, len(pngs))
    offset = len(head) + 16 * len(pngs)
    entries, blobs = b"", b""
    for size, png in pngs:
        dim = 0 if size >= 256 else size   # 0 means 256
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset)
        blobs += png
        offset += len(png)
    return head + entries + blobs


def icns_bytes(pngs: dict[int, bytes]) -> bytes:
    """An .icns file from {size: PNG data}."""
    body = b"".join(kind + struct.pack(">I", 8 + len(pngs[size])) + pngs[size] for kind, size in ICNS)
    return b"icns" + struct.pack(">I", 8 + len(body)) + body


def render(sizes=SIZES) -> list[tuple[int, bytes]]:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.path.insert(0, str(HERE.parent))
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QGuiApplication
    from music_scout.app.tray import icon_pixmap
    app = QGuiApplication.instance() or QGuiApplication([])  # noqa: F841 - painting needs one
    out = []
    for size in sizes:
        data = QByteArray()
        buf = QBuffer(data)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        icon_pixmap(size).save(buf, "PNG")
        buf.close()
        out.append((size, bytes(data.data())))
    return out


def main() -> int:
    if sys.platform == "darwin":
        out = OUT_MAC
        out.write_bytes(icns_bytes(dict(render(sorted({size for _, size in ICNS})))))
    else:
        out = OUT
        out.write_bytes(ico_bytes(render()))
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
