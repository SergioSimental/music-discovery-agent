"""The Windows title bar in the theme's colors (C2).

Windows draws the bar along the top of the window (the title, minimise and close) itself, light by default,
so a dark Music Scout sat under a white bar. Windows 10 (from 2019) and 11 can be asked for a dark bar;
Windows 11 can also be given the exact colors. Anything Windows doesn't support is simply skipped, and on
other systems nothing happens. No Qt here, so it can be tested anywhere."""
from __future__ import annotations

import sys

DARK_MODE = 20          # DWMWA_USE_IMMERSIVE_DARK_MODE (Windows 10 2004 and later, Windows 11)
DARK_MODE_OLD = 19      # the same, on Windows 10 1809 to 1909
CAPTION_COLOR = 35      # DWMWA_CAPTION_COLOR (Windows 11)
TEXT_COLOR = 36         # DWMWA_TEXT_COLOR (Windows 11)


def colorref(hex_: str) -> int:
    """'#RRGGBB' -> Windows COLORREF (0x00BBGGRR)."""
    r, g, b = int(hex_[1:3], 16), int(hex_[3:5], 16), int(hex_[5:7], 16)
    return r | (g << 8) | (b << 16)


def _windows_setter():
    import ctypes
    from ctypes import wintypes
    fn = ctypes.windll.dwmapi.DwmSetWindowAttribute
    fn.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    fn.restype = ctypes.c_long

    def set_attr(hwnd: int, attr: int, value: int) -> int:
        v = wintypes.DWORD(value)
        return fn(wintypes.HWND(hwnd), attr, ctypes.byref(v), ctypes.sizeof(v))
    return set_attr


def apply(hwnd: int, dark: bool, caption: str | None = None, text: str | None = None, set_attr=None) -> bool:
    """Ask Windows for a dark or light title bar and, where supported, these exact colors.
    Returns True if Windows accepted the dark/light request. set_attr(hwnd, attr, value) -> HRESULT
    (0 = OK) can be passed in for tests; by default it's Windows' own DwmSetWindowAttribute."""
    if set_attr is None:
        if sys.platform != "win32":
            return False
        try:
            set_attr = _windows_setter()
        except (OSError, AttributeError):
            return False
    try:
        ok = set_attr(hwnd, DARK_MODE, int(dark)) == 0 or set_attr(hwnd, DARK_MODE_OLD, int(dark)) == 0
        if caption:
            set_attr(hwnd, CAPTION_COLOR, colorref(caption))   # refused before Windows 11: that's fine
        if text:
            set_attr(hwnd, TEXT_COLOR, colorref(text))
        return ok
    except OSError:
        return False
