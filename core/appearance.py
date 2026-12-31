"""Coordinated starting points. Store regular preferences so each stays editable."""
import re

LOOKS = {
    "grove": {
        "theme": "LIGHT", "accent": "forest", "sidebar_style": "FOREST",
        "font_family": "SYSTEM", "heading_font": "SERIF", "card_style": "ROUNDED",
    },
    "harbour": {
        "theme": "LIGHT", "accent": "marine", "sidebar_style": "MIDNIGHT",
        "font_family": "SYSTEM", "heading_font": "SANS", "card_style": "SQUARE",
    },
    "mulberry": {
        "theme": "SYSTEM", "accent": "plum", "sidebar_style": "BRASS",
        "font_family": "LEGIBLE", "heading_font": "SERIF", "card_style": "ROUNDED",
    },
    "graphite": {
        "theme": "DARK", "accent": "slate", "sidebar_style": "CHARCOAL",
        "font_family": "SYSTEM", "heading_font": "SANS", "card_style": "ROUNDED",
    },
    "coast": {
        "theme": "LIGHT", "accent": "cobalt", "sidebar_style": "MIDNIGHT",
        "font_family": "LEGIBLE", "heading_font": "SANS", "card_style": "ROUNDED",
    },
    "cedar": {
        "theme": "DARK", "accent": "pine", "sidebar_style": "FOREST",
        "font_family": "SYSTEM", "heading_font": "SERIF", "card_style": "SQUARE",
    },
    "orchid": {
        "theme": "SYSTEM", "accent": "violet", "sidebar_style": "CHARCOAL",
        "font_family": "SYSTEM", "heading_font": "SANS", "card_style": "ROUNDED",
    },
    "savanna": {
        "theme": "LIGHT", "accent": "copper", "sidebar_style": "BRASS",
        "font_family": "SERIF", "heading_font": "SERIF", "card_style": "SQUARE",
    },
}
HEX_COLOUR = re.compile(r"\A#[0-9a-fA-F]{6}\Z", re.ASCII)


def readable_fill(colour):
    """Keep the chosen colour, darkening pale fills for white text and hover."""
    def linear(channel):
        c = channel / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    rgb = [int(colour[i:i + 2], 16) for i in (1, 3, 5)]
    while sum(linear(c) * w for c, w in zip(rgb, (0.2126, 0.7152, 0.0722))) > .13:
        rgb = [int(c * .95) for c in rgb]
    return "#%02x%02x%02x" % tuple(rgb)
