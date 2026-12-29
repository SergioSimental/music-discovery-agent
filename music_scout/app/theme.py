"""The app's look: colours, fonts, text size and layout, turned into one Qt stylesheet.

No Qt imports here, so the colour maths, the checks and theme files can be tested on their own.
A theme file (.mstheme) is JSON holding only these fields; importing one reads nothing else.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import asdict, dataclass, field, fields, replace

HEX = re.compile(r"#[0-9a-fA-F]{6}")
THEME_SUFFIX = ".mstheme"
MAX_THEME_BYTES = 64_000

DENSITIES = {"compact": 4, "comfortable": 8, "spacious": 13}     # table row padding, px
SIDES = ("left", "right", "icons")
COLOUR_BLIND = {   # (liked, not for me): told apart by lightness too, and always shown with ✓ / ✕
    "off": ("#3DBE8E", "#FF8A8A"),
    "red-green": ("#5AA9FF", "#FFB454"),
    "blue-yellow": ("#2EC4B6", "#FF6FB5"),
    "greyscale": ("#FFFFFF", "#A8A8A8"),
}
ADVANCED = ("sidebar", "panel2", "border", "muted", "link", "highlight", "liked", "disliked")
COLUMNS = ("because", "fans", "check", "verdict")


@dataclass(frozen=True)
class Colours:
    bg: str
    surface: str
    text: str
    accent: str
    button_text: str


PRESETS: dict[str, Colours] = {
    "Charcoal": Colours("#2B2D31", "#35383D", "#ECECEC", "#0F7B5F", "#FFFFFF"),
    "Midnight": Colours("#1E2433", "#283044", "#E6EAF2", "#3D6FE0", "#FFFFFF"),
    "Forest": Colours("#1F2A24", "#29372F", "#E4EFE7", "#357A43", "#FFFFFF"),
    "Plum": Colours("#2A2230", "#352C3D", "#EFE6F4", "#7E45C4", "#FFFFFF"),
    "Slate": Colours("#263238", "#304048", "#E3EBEF", "#1F7896", "#FFFFFF"),
    "Warm": Colours("#2E2A27", "#3A3531", "#F1EAE2", "#B5542B", "#FFFFFF"),
    "Dusk": Colours("#2D2733", "#3A3242", "#F3E9EE", "#B83E63", "#FFFFFF"),
    "Light": Colours("#F3F3F3", "#FFFFFF", "#1F1F1F", "#0F7B5F", "#FFFFFF"),
}
DEFAULT_PRESET = "Charcoal"
HIGH_CONTRAST = Colours("#0A0A0A", "#000000", "#FFFFFF", "#FFD400", "#000000")


@dataclass(frozen=True)
class Appearance:
    colours: Colours = PRESETS[DEFAULT_PRESET]
    overrides: dict = field(default_factory=dict)   # any of ADVANCED -> "#RRGGBB"; missing means automatic
    font: str = "Segoe UI"
    heading_font: str = "Segoe UI"
    mono_font: str = "Consolas"
    size: int = 100                                 # percent, 90-150
    density: str = "comfortable"
    side: str = "left"
    radius: int = 6                                 # px, 0-16
    columns: tuple[str, ...] = COLUMNS
    show_cards: bool = True
    high_contrast: bool = False
    colour_blind: str = "off"
    follow_windows: bool = False                    # off: Music Scout stays dark
    windows_accent: bool = False

    # ---- to and from plain data (settings file, theme files) --------------------------------------------
    def to_dict(self) -> dict:
        d = asdict(self)
        d["columns"] = list(self.columns)
        return d

    @classmethod
    def from_dict(cls, raw) -> "Appearance":
        """Anything missing, of the wrong type or out of range falls back to the default for that field."""
        base = cls()
        if not isinstance(raw, dict):
            return base
        out = {}
        c = raw.get("colours")
        if isinstance(c, dict):
            vals = {f.name: c.get(f.name) for f in fields(Colours)}
            dc = base.colours
            out["colours"] = Colours(**{k: (v.upper() if isinstance(v, str) and HEX.fullmatch(v) else getattr(dc, k))
                                        for k, v in vals.items()})
        o = raw.get("overrides")
        if isinstance(o, dict):
            out["overrides"] = {k: v.upper() for k, v in o.items()
                                if k in ADVANCED and isinstance(v, str) and HEX.fullmatch(v)}
        for name in ("font", "heading_font", "mono_font"):
            v = raw.get(name)
            if isinstance(v, str) and 0 < len(v.strip()) <= 100 and v.isprintable() and not set(v) & set('";{}\\'):
                out[name] = v.strip()
        v = raw.get("size")
        if isinstance(v, int) and not isinstance(v, bool):
            out["size"] = min(150, max(90, v))
        v = raw.get("radius")
        if isinstance(v, int) and not isinstance(v, bool):
            out["radius"] = min(16, max(0, v))
        if isinstance(raw.get("density"), str) and raw["density"] in DENSITIES:
            out["density"] = raw["density"]
        if isinstance(raw.get("side"), str) and raw["side"] in SIDES:
            out["side"] = raw["side"]
        if isinstance(raw.get("colour_blind"), str) and raw["colour_blind"] in COLOUR_BLIND:
            out["colour_blind"] = raw["colour_blind"]
        cols = raw.get("columns")
        if isinstance(cols, list) and all(isinstance(x, str) for x in cols):
            out["columns"] = tuple(x for x in COLUMNS if x in cols)
        for name in ("show_cards", "high_contrast", "follow_windows", "windows_accent"):
            if isinstance(raw.get(name), bool):
                out[name] = raw[name]
        return replace(base, **out)


# ---- colour maths ---------------------------------------------------------------------------------------

def _rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def mix(a: str, b: str, t: float) -> str:
    """a moved t of the way towards b."""
    A, B = _rgb(a), _rgb(b)
    return "#" + "".join(f"{round(x + (y - x) * t):02X}" for x, y in zip(A, B))


def luminance(h: str) -> float:
    def ch(v):
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(v) for v in _rgb(h))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    """WCAG contrast ratio, 1 to 21. Body text needs 4.5."""
    x, y = luminance(a), luminance(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)


def readable(colour: str, behind: str, need: float = 4.5) -> str:
    """The same colour, lightened (on dark) or darkened (on light) just enough to be read on `behind`."""
    target = "#FFFFFF" if luminance(behind) < 0.18 else "#000000"
    for step in range(21):
        c = mix(colour, target, step / 20)
        if contrast(c, behind) >= need:
            return c
    return target


def is_dark(h: str) -> bool:
    return luminance(h) < 0.18


@dataclass(frozen=True)
class Palette:
    bg: str
    surface: str
    text: str
    accent: str
    button_text: str
    sidebar: str
    panel2: str
    border: str
    muted: str
    text2: str
    link: str
    highlight: str
    liked: str
    disliked: str
    danger: str
    hc: bool
    edge: str = ""   # outline of fields and buttons: 3:1 or more against what's around them (A5)


def palette(a: Appearance, system_dark: bool | None = None, system_accent: str | None = None) -> Palette:
    """The full set of colours: your main colours plus those worked out from them (or your overrides).
    system_dark / system_accent come from Windows when follow_windows / windows_accent are on."""
    c = a.colours
    if a.follow_windows and system_dark is not None and is_dark(c.surface) != system_dark:
        c = PRESETS[DEFAULT_PRESET] if system_dark else PRESETS["Light"]
    if a.windows_accent and system_accent and HEX.fullmatch(system_accent):
        c = replace(c, accent=system_accent.upper(),
                    button_text="#000000" if contrast("#000000", system_accent) > contrast("#FFFFFF", system_accent)
                    else "#FFFFFF")
    if a.high_contrast:
        c = HIGH_CONTRAST
    dark = is_dark(c.surface)
    liked, disliked = COLOUR_BLIND[a.colour_blind]
    if not dark and a.colour_blind == "greyscale":
        liked, disliked = "#222222", "#6B6B6B"
    elif not dark:   # the same hues, darker, so they read on a light background
        liked, disliked = mix(liked, "#000000", 0.45), mix(disliked, "#000000", 0.4)
    auto = {
        "sidebar": mix(c.bg, "#000000", 0.18 if dark else 0.05),
        "panel2": mix(c.surface, c.bg, 0.5),
        "border": "#FFFFFF" if a.high_contrast else mix(c.surface, c.text, 0.18),
        "muted": "#FFFFFF" if a.high_contrast else mix(c.text, c.surface, 0.32),
        "link": c.accent if a.high_contrast else (mix(c.accent, "#FFFFFF", 0.55) if dark else mix(c.accent, "#000000", 0.25)),
        "highlight": mix(c.accent, c.surface, 0.75),
        "liked": readable(liked, c.surface),
        "disliked": readable(disliked, c.surface),
    }
    o = {} if a.high_contrast else a.overrides
    v = {k: o.get(k, auto[k]) for k in ADVANCED}
    edge = control_edge(c.surface, c.bg, v["panel2"], c.text, v["border"])
    return Palette(edge=edge, bg=c.bg, surface=c.surface, text=c.text, accent=c.accent, button_text=c.button_text,
                   text2=mix(c.text, c.surface, 0.12), danger="#FF9A9A" if dark else "#A4262C", hc=a.high_contrast,
                   **v)


def control_edge(surface: str, bg: str, panel2: str, text: str, border: str) -> str:
    """The outline of a control (text box, number box, dropdown, button): at least 3:1 against every color it
    can sit on or hold, so you can see where to click or type. The usual border if it already is; otherwise
    the panel color moved toward the text color just far enough."""
    around = (surface, bg, panel2)
    if min(contrast(border, x) for x in around) >= 3:
        return border
    for step in range(18, 101, 2):
        e = mix(surface, text, step / 100)
        if min(contrast(e, x) for x in around) >= 3:
            return e
    return text


def contrast_checks(p: Palette) -> list[tuple[str, float]]:
    """(what, ratio) for the pairs that matter most. Each needs 4.5 or more."""
    return [
        ("Text on panels", contrast(p.text, p.surface)),
        ("Text on the background", contrast(p.text, p.bg)),
        ("Secondary text on panels", contrast(p.muted, p.surface)),
        ("Button text on buttons", contrast(p.button_text, p.accent)),
        ("Links on panels", contrast(p.link, p.surface)),
    ]


def worst_problem(p: Palette) -> str | None:
    bad = [(name, r) for name, r in contrast_checks(p) if r < 4.5]
    if not bad:
        return None
    name, r = min(bad, key=lambda x: x[1])
    return f"{name} is hard to read ({r:.1f}:1; it needs at least 4.5:1)."


# ---- the stylesheet -------------------------------------------------------------------------------------

def focus_colour(p: Palette) -> str:
    """The keyboard focus ring: readable (3:1 or more) on the background, panels and inner panels alike."""
    if p.hc:
        return "#FFD400"
    c = p.link
    for behind in (p.bg, p.surface, p.panel2):
        c = readable(c, behind, 3.0)
    return c


def _font(name: str, fallback: str) -> str:
    return f'"{name}", "{fallback}"' if name != fallback else f'"{name}"'


def arrow_svg(direction: str, colour: str) -> str:
    """A small chevron for spin boxes and dropdowns ("up"/"down"), or the tick in a ticked checkbox ("tick").
    Qt stylesheets can't draw CSS 'border triangles' (they come out as bars), so these are images."""
    if direction == "tick":
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 16 16">'
                f'<polyline points="3.5,8.5 6.5,11.5 12.5,4.5" fill="none" stroke="{colour}" stroke-width="2.2" '
                f'stroke-linecap="round" stroke-linejoin="round"/></svg>')
    pts = "2,7 6,3 10,7" if direction == "up" else "2,4 6,8 10,4"
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="12" height="11" viewBox="0 0 12 11">'
            f'<polyline points="{pts}" fill="none" stroke="{colour}" stroke-width="1.8" '
            f'stroke-linecap="round" stroke-linejoin="round"/></svg>')


def normal_pt(platform: str = sys.platform) -> int:
    """The normal body text. A point is 1.33 pixels on Windows and Linux but exactly 1 on a Mac, so the same number
    would look a quarter smaller there. 13 is what a Mac's own apps use."""
    return 13 if platform == "darwin" else 10


NORMAL_PT = normal_pt()


def stylesheet(a: Appearance, p: Palette, arrows: dict[str, str] | None = None) -> str:
    """arrows: optional {"up", "down", "up_off", "down_off", "tick", "tick_off"} -> image file paths
    (from arrow_svg)."""
    arrow_rules = ""
    if arrows:
        u = {k: v.replace("\\", "/") for k, v in arrows.items()}
        arrow_rules = (
            f'QSpinBox::up-arrow {{ image: url("{u["up"]}"); width: 12px; height: 11px; }}\n'
            f'QSpinBox::down-arrow {{ image: url("{u["down"]}"); width: 12px; height: 11px; }}\n'
            f'QSpinBox::up-arrow:disabled, QSpinBox::up-arrow:off {{ image: url("{u["up_off"]}"); }}\n'
            f'QSpinBox::down-arrow:disabled, QSpinBox::down-arrow:off {{ image: url("{u["down_off"]}"); }}\n'
            f'QComboBox::drop-down {{ border: none; width: 24px; background: transparent; }}\n'
            f'QComboBox::down-arrow {{ image: url("{u["down"]}"); width: 12px; height: 11px; }}\n'
            f'QComboBox::down-arrow:disabled {{ image: url("{u["down_off"]}"); }}\n'
            f'QCheckBox::indicator:checked {{ image: url("{u["tick"]}"); }}\n'
            f'QCheckBox::indicator:checked:disabled {{ image: url("{u["tick_off"]}"); }}\n')
    pad = DENSITIES[a.density]
    r = a.radius
    pt = round(NORMAL_PT * a.size / 100, 1)   # Qt point sizes
    hc_border = "2px solid #FFFFFF" if p.hc else f"1px solid {p.border}"
    control = "2px solid #FFFFFF" if p.hc else f"1px solid {p.edge or p.border}"   # fields and buttons (A5)
    body = _font(a.font, "Segoe UI")
    head = _font(a.heading_font, "Segoe UI")
    mono = _font(a.mono_font, "Consolas")
    focus = focus_colour(p)
    return f"""
* {{ font-family: {body}; font-size: {pt}pt; color: {p.text}; }}
QMainWindow, QWidget#page, QScrollArea, QScrollArea > QWidget > QWidget {{ background: {p.bg}; }}
QFrame#panel QScrollArea, QFrame#panel QScrollArea > QWidget > QWidget, QWidget#plain {{ background: transparent; }}
QWidget#sidebar {{ background: {p.sidebar}; border: none; }}
QWidget#sidebar QLabel#appName {{ font-family: {head}; font-size: {pt * 1.15:.1f}pt; font-weight: 600; }}
QPushButton#nav {{ text-align: left; padding: 9px 12px; border: none; border-radius: {r}px; background: transparent;
  color: {p.text2}; min-height: 26px; }}
QPushButton#nav:hover {{ background: {p.panel2}; }}
QPushButton#nav:checked {{ background: {p.surface}; color: {p.text}; font-weight: 600; }}
QFrame#card, QFrame#panel {{ background: {p.surface}; border: {hc_border}; border-radius: {r + 2}px; }}
QFrame#inner {{ background: {p.panel2}; border: 1px solid {p.border}; border-radius: {r}px; }}
QFrame#dashed {{ background: transparent; border: 1px dashed {p.border}; border-radius: {r + 2}px; }}
QFrame#signedIn {{ background: {p.panel2}; border: 1px solid {p.border}; border-radius: {r}px; }}
QLabel {{ background: transparent; }}
QLabel#h1 {{ font-family: {head}; font-size: {pt * 1.7:.1f}pt; font-weight: 600; }}
QLabel#h2 {{ font-family: {head}; font-size: {pt * 1.2:.1f}pt; font-weight: 600; }}
QLabel#muted, QLabel#small {{ color: {p.muted}; }}
QLabel#small {{ font-size: {pt * 0.9:.1f}pt; }}
QLabel#big {{ font-size: {pt * 1.35:.1f}pt; font-weight: 600; }}
QFrame#okBox {{ background: {p.highlight}; border: none; border-radius: {r + 2}px; }}
QFrame#errorBox {{ background: {p.surface}; border: 2px solid {p.disliked}; border-radius: {r + 2}px; }}
QFrame#wizFoot {{ background: {p.bg}; border-top: 1px solid {p.border}; }}
QFrame#wizStep {{ background: transparent; border: 2px solid transparent; border-radius: {r}px; }}
QFrame#wizStep[state="current"] {{ background: {p.highlight}; }}
QFrame#wizStep[kbfocus="true"] {{ border: 2px solid {focus}; }}
QFrame#wizStep[state="locked"] QLabel#wizStepTitle {{ color: {p.muted}; }}
QLabel#wizStepTitle {{ font-weight: 600; }}
QLabel#wizDot {{ border: 2px solid {p.edge or p.border}; border-radius: 13px; color: {p.text}; font-weight: 600; }}
QLabel#wizDot[state="done"] {{ background: {p.liked}; border-color: {p.liked}; color: {p.bg}; }}
QLabel#wizDot[state="current"] {{ border-color: {p.text}; }}
QLabel#warnMark {{ color: {p.danger}; font-weight: 700; font-size: {pt * 1.2:.1f}pt; }}
QLabel#testStrip {{ background: #FFD24A; color: #1A1A1A; font-weight: 700; padding: 5px 12px; }}
QFrame#colourRow {{ background: transparent; border: 2px solid transparent; border-radius: {r}px; }}
QFrame#colourRow:hover {{ background: {p.panel2}; }}
QFrame#colourRow[selected="true"] {{ background: {p.highlight}; }}
QFrame#colourRow:focus {{ border: 2px solid {focus}; }}
QLabel#rowName {{ font-weight: 600; }}
QLabel#groupTitle {{ color: {p.muted}; font-size: {pt * 0.85:.1f}pt; font-weight: 600; letter-spacing: 1px; }}
QLabel#chip {{ color: {p.text2}; border: 1px solid {p.border}; border-radius: 9px; padding: 1px 8px;
  font-size: {pt * 0.85:.1f}pt; }}
QLabel#badge {{ background: #FFD24A; color: #111111; border-radius: 9px; padding: 0 6px; font-weight: 600; }}
QPushButton#link {{ background: transparent; border: none; color: {p.link}; text-decoration: underline;
  padding: 0 2px; font-size: {pt * 0.9:.1f}pt; }}
QPushButton#link:focus {{ border: 2px solid {focus}; }}
QLabel#ok {{ color: {p.liked}; font-weight: 600; }}
QLabel#bad {{ color: {p.danger}; font-weight: 600; }}
QLabel#mono, QPlainTextEdit#log {{ font-family: {mono}; font-size: {pt * 0.9:.1f}pt; }}
QLabel a, QTextBrowser a {{ color: {p.link}; }}
QPushButton {{ background: {p.surface}; color: {p.text}; border: {control}; border-radius: {r}px; padding: 7px 14px;
  min-height: 22px; }}
QPushButton:hover {{ background: {p.panel2}; }}
QPushButton:disabled {{ color: {p.muted}; border-color: {p.panel2}; }}
QPushButton#primary {{ background: {p.accent}; color: {p.button_text}; border: {"2px solid #FFFFFF" if p.hc else "none"};
  font-weight: 600; }}
QPushButton#primary:hover {{ background: {mix(p.accent, p.text, 0.12)}; }}
QPushButton#primary:disabled {{ background: {p.panel2}; color: {p.muted}; border: 1px solid {p.border}; }}
QPushButton#danger {{ color: {p.danger}; }}
QPushButton#danger:disabled {{ color: {p.muted}; }}
QLabel#chipSplit, QLabel#chipHit {{ color: {p.text}; border: 1px solid {p.edge or p.border}; border-radius: 9px;
    padding: 1px 8px; font-size: {pt * 0.92:.1f}pt; }}
QLabel#chipHit {{ border-color: {p.liked}; }}
QPushButton#mini, QPushButton#chipLiked, QPushButton#chipNot {{ padding: 2px 9px; min-height: 0; min-width: 0; }}
QSpinBox::up-button, QSpinBox::down-button {{ background: {p.panel2}; border: none; width: 18px; }}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {{ background: {p.border}; }}
{arrow_rules}QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{ color: {p.muted}; background: {p.panel2}; }}
QPushButton#segment {{ background: {p.panel2}; }}
QPushButton#genre {{ background: transparent; border: 1px solid {p.edge or p.border}; border-radius: 12px; padding: 3px 9px;
    font-size: {pt * 0.92:.1f}pt; }}
QPushButton#genre:checked {{ background: {p.highlight}; border-color: {p.accent}; }}
QPushButton#segment:checked {{ background: {p.highlight}; border: 1px solid {p.accent}; }}
QPushButton#chipLiked {{ color: {p.liked}; font-weight: 600; }}
QPushButton#chipNot {{ color: {p.disliked}; font-weight: 600; }}
QLineEdit, QSpinBox, QComboBox, QFontComboBox, QPlainTextEdit, QTextBrowser {{ background: {p.bg}; color: {p.text};
  border: {control}; border-radius: {max(r - 2, 0)}px; padding: 5px 8px; selection-background-color: {p.accent};
  selection-color: {p.button_text}; }}
QComboBox QAbstractItemView {{ background: {p.surface}; color: {p.text}; selection-background-color: {p.highlight}; }}
QPlainTextEdit#log {{ background: {mix(p.bg, "#000000", 0.3)}; }}
QTextBrowser {{ background: {p.surface}; padding: 14px 18px; }}
QTableWidget, QListWidget {{ background: {p.surface}; alternate-background-color: {p.panel2}; color: {p.text};
  border: {hc_border}; border-radius: {r}px; gridline-color: {p.border}; selection-background-color: {p.highlight};
  selection-color: {p.text}; }}
QTableWidget::item, QListWidget::item {{ padding: {pad}px 8px; border-bottom: 1px solid {p.border}; }}
QHeaderView::section {{ background: {p.panel2}; color: {p.muted}; border: none; border-bottom: 1px solid {p.border};
  padding: 7px 8px; font-weight: 600; }}
QTableCornerButton::section {{ background: {p.panel2}; border: none; }}
QProgressBar {{ background: {p.border}; border: none; border-radius: 4px; height: 8px; text-align: center;
  color: transparent; }}
QProgressBar::chunk {{ background: {p.accent}; border-radius: 4px; }}
QCheckBox, QRadioButton {{ spacing: 8px; }}
QCheckBox::indicator {{ width: 16px; height: 16px; border: 2px solid {p.muted}; border-radius: 3px; background: {p.bg}; }}
QCheckBox::indicator:checked {{ background: {p.accent}; border-color: {p.accent}; }}
QCheckBox::indicator:disabled {{ border-color: {p.border}; }}
QSlider::groove:horizontal {{ height: 6px; background: {p.border}; border-radius: 3px; }}
QSlider::handle:horizontal {{ width: 16px; margin: -6px 0; border-radius: 8px; background: {p.accent}; }}
QTabBar::tab {{ background: {p.surface}; color: {p.text}; border: 1px solid {p.border}; padding: 8px 16px;
  border-radius: {r}px; margin-right: 6px; }}
QTabBar::tab:selected {{ background: {p.accent}; color: {p.button_text}; border-color: {p.accent}; font-weight: 600; }}
QTabWidget::pane {{ border: none; }}
QTabWidget::tab-bar {{ left: 0; }}
QTabBar {{ background: transparent; border: none; qproperty-drawBase: 0; }}
QTabBar QToolButton {{ background: {p.surface}; border: 1px solid {p.border}; border-radius: {r}px; }}
QScrollBar:vertical {{ background: transparent; width: 12px; }}
QScrollBar::handle:vertical {{ background: {p.border}; border-radius: 5px; min-height: 30px; }}
QScrollBar:horizontal {{ background: transparent; height: 12px; }}
QScrollBar::handle:horizontal {{ background: {p.border}; border-radius: 5px; min-width: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QStatusBar {{ background: {p.sidebar}; color: {p.muted}; }}
QToolTip {{ background: {p.surface}; color: {p.text}; border: 1px solid {p.border}; }}
/* Keyboard focus: a 2 px ring in a colour that stands out from every background (padding shrinks to match,
   so nothing moves). Buttons take focus from Tab, not from a mouse click, so the ring follows the keyboard. */
QPushButton:focus {{ border: 2px solid {focus}; padding: 6px 13px; }}
QPushButton#primary:focus {{ border: 2px solid {focus}; padding: 5px 12px; }}
QPushButton#nav:focus {{ border: none; padding: 9px 12px; }}
QPushButton#nav[kbfocus="true"] {{ border: 2px solid {focus}; padding: 7px 10px; }}
QPushButton#mini:focus, QPushButton#chipLiked:focus, QPushButton#chipNot:focus {{ border: 2px solid {focus}; padding: 0px 7px; }}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QFontComboBox:focus, QPlainTextEdit:focus, QTextBrowser:focus,
QTableWidget:focus, QListWidget:focus {{ border: 2px solid {focus}; }}
QCheckBox::indicator:focus {{ border: 2px solid {focus}; }}
QCheckBox:focus {{ color: {p.text}; }}
QSlider::handle:horizontal:focus {{ border: 2px solid {focus}; }}
QTabBar::tab:focus {{ border: 2px solid {focus}; }}
QMessageBox, QDialog {{ background: {p.bg}; }}
"""


# ---- theme files ----------------------------------------------------------------------------------------

def export_theme(name: str, a: Appearance) -> str:
    return json.dumps({"music_scout_theme": 1, "name": name[:60], **a.to_dict()}, indent=1)


class ThemeFileError(ValueError):
    pass


def import_theme(raw: bytes) -> tuple[str, Appearance]:
    """Read a .mstheme file. Only colours, fonts, text size and layout are taken from it."""
    if len(raw) > MAX_THEME_BYTES:
        raise ThemeFileError("That file is too big to be a Music Scout theme.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ThemeFileError("That file isn't a Music Scout theme (it can't be read as one).") from None
    if not isinstance(data, dict) or data.get("music_scout_theme") != 1:
        raise ThemeFileError("That file isn't a Music Scout theme.")
    name = data.get("name") if isinstance(data.get("name"), str) else "Imported theme"
    name = " ".join("".join(ch for ch in name if ch.isprintable()).split())[:60] or "Imported theme"
    return name, Appearance.from_dict(data)
