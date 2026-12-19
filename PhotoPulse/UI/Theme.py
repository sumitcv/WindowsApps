"""Light ("Crisp Studio") and Dark ("Slate") themes.

Theme.qss is a template: every ``@token`` is replaced with the active
palette's colour. Custom-painted widgets (grid tiles, sidebar cards,
filmstrip, histogram) read colours through ``color()`` at paint time, so
switching themes only needs a stylesheet swap plus a repaint.
"""
from __future__ import annotations

import re
from pathlib import Path

from PySide6.QtGui import QColor, QPalette

THEME_DARK, THEME_LIGHT = "dark", "light"
DEFAULT_THEME = THEME_DARK
QSS_PATH = Path(__file__).resolve().parent / "Theme.qss"

PALETTES: dict[str, dict[str, str]] = {
    THEME_DARK: {
        "surface": "#12161F", "card": "#1A202C", "cardHover": "#202838", "pill": "#1F2633",
        "border": "#2A3344", "borderStrong": "#3A4558", "input": "#0F131B",
        "text": "#E6EAF2", "textStrong": "#FFFFFF", "textMuted": "#8B95A7", "textFaint": "#5F6B80",
        "accent": "#3B82F6", "accentHover": "#5094F8", "accentText": "#FFFFFF", "accentSoft": "#1D3357",
        "good": "#22C55E", "goodSoft": "#11291C", "keepBg": "#11291C", "keepBorder": "#22C55E", "keepText": "#7EE2A2",
        "danger": "#EF4444", "dangerSoft": "#2E161B", "dangerText": "#FF8B8B",
        "warn": "#F2C94C", "star": "#F5C542",
        "selection": "#1D3357", "tile": "#1A202C", "tileHover": "#222A38", "placeholder": "#56627A",
        "scroll": "#2E3747", "scrollHover": "#3F4A5E", "shadow": "#0A0D13", "statusBar": "#0F131B",
    },
    THEME_LIGHT: {
        "surface": "#FFFFFF", "card": "#FFFFFF", "cardHover": "#F5F7FA", "pill": "#F1F3F6",
        "border": "#E2E5EA", "borderStrong": "#C9CFD8", "input": "#FFFFFF",
        "text": "#1C2230", "textStrong": "#0B0F19", "textMuted": "#5F6B7A", "textFaint": "#9AA3B0",
        "accent": "#3D4ED6", "accentHover": "#4C5DE3", "accentText": "#FFFFFF", "accentSoft": "#E6E9FC",
        "good": "#16A34A", "goodSoft": "#E7F6EC", "keepBg": "#22A05A", "keepBorder": "#1E8E50", "keepText": "#FFFFFF",
        "danger": "#DC2626", "dangerSoft": "#FFFFFF", "dangerText": "#D92D2D",
        "warn": "#B7791F", "star": "#E8A912",
        "selection": "#DCE3FD", "tile": "#F1F3F6", "tileHover": "#E8EBF0", "placeholder": "#A3ACB9",
        "scroll": "#CDD3DC", "scrollHover": "#B4BCC8", "shadow": "#D5DAE1", "statusBar": "#F7F8FA",
    },
}

_current = DEFAULT_THEME


def normalize(name: str | None) -> str:
    return name if name in PALETTES else DEFAULT_THEME


def currentTheme() -> str:
    return _current


def color(token: str, alpha: int | None = None) -> QColor:
    """Colour of *token* in the active theme (optionally with an alpha 0-255)."""
    value = QColor(PALETTES[_current][token])
    if alpha is not None:
        value.setAlpha(alpha)
    return value


def styleSheet(name: str) -> str:
    """Theme.qss with every @token replaced by the palette value (unknown tokens are left untouched)."""
    palette = PALETTES[normalize(name)]
    template = QSS_PATH.read_text(encoding="utf-8") if QSS_PATH.exists() else ""
    return re.sub(r"@([A-Za-z]+)", lambda m: palette.get(m.group(1), m.group(0)), template)


def qtPalette(name: str) -> QPalette:
    colors = PALETTES[normalize(name)]
    palette = QPalette()
    for role, token in ((QPalette.Window, "surface"), (QPalette.Base, "surface"), (QPalette.AlternateBase, "card"),
                        (QPalette.Text, "text"), (QPalette.WindowText, "text"), (QPalette.Button, "card"),
                        (QPalette.ButtonText, "text"), (QPalette.Highlight, "selection"),
                        (QPalette.HighlightedText, "textStrong"), (QPalette.ToolTipBase, "card"),
                        (QPalette.ToolTipText, "text"), (QPalette.PlaceholderText, "textFaint"),
                        (QPalette.Mid, "border"), (QPalette.Dark, "borderStrong")):
        palette.setColor(role, QColor(colors[token]))
    return palette


def applyTheme(app, name: str | None) -> str:
    """Make *name* the active theme for the whole application; returns the normalized name."""
    global _current
    _current = normalize(name)
    app.setPalette(qtPalette(_current))
    app.setStyleSheet(styleSheet(_current))
    return _current
