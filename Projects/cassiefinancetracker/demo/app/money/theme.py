"""Night Sakura for Streamlit and plotly: palettes, plotly templates, injected CSS, tiles, callouts.

Two looks, dark and light, with the same keys and the same role for each (the user's request,
2026-12-09: a light theme made the way the VS Code light theme was). The dark colors come from
night-sakura/palette.js (its `site` and `soft` objects), which copies the portfolio site's
style.css; the light ones from night-sakura/palette-light.js, where each pastel becomes a deeper
version of its hue so text stays readable on the warm paper background. Change a color there
first, then here.

The look in use is chosen with the toggle at the bottom of the sidebar and stored in the database
(meta "theme"). Streamlit has no API to set its theme, but it sends its [theme] config with every
rerun and the browser applies it whenever it changes, so apply_theme sets those options and reruns.
Code that draws reads `current()`; the module-level PALETTE, SERIES, CSS... are the dark look's,
the startup default that .streamlit/config.toml holds.
"""

from __future__ import annotations

import html
import time
from collections.abc import Sequence
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from string import Template
from typing import Any, Literal

import plotly.graph_objects as go
import plotly.io as pio
import streamlit as st
from streamlit import config as st_config
from streamlit.runtime.scriptrunner import get_script_run_ctx

from money.account_colors import ACCOUNT_COLORS

Mode = Literal["dark", "light"]
MODES: tuple[Mode, ...] = ("dark", "light")

DARK_PALETTE: dict[str, str] = {
    "bg": "#0d0d0f",
    "surface": "#17171a",
    "border": "#2a2a2f",
    "text": "#c9c9cf",
    "muted": "#8a8a92",
    "white": "#ffffff",
    "pink": "#f6b3c5",
    "pinkDim": "#d98ba1",
    "lavender": "#c3a9ec",
    "sage": "#b6cfa6",
    "peach": "#f3c7a5",
    "mint": "#a8d8c0",
    "butter": "#e8d3a0",
    "amber": "#e6b673",
    "red": "#f05a64",
    # Dashboard-only, not in palette.js: a pastel sky blue for Rent & utilities, the user's choice
    # (2026-11-29) and the theme's one blue. Near the pink's lightness and softness, so it sits with
    # the pastels. Plotly's and Streamlit's default blues stay out.
    "sky": "#a3c4f3",
    # Dashboard-only too: investment accounts' colour, the user's choice (2026-12-01). Deeper than
    # lavender (checking's colour), so the two tell apart, and still a violet, not a blue.
    "violet": "#a78bdb",
}

# The light look: night-sakura/palette-light.js's colors under the dark keys' roles. Headings and
# links stay cherry blossom, buttons stay lavender (the VS Code light theme's deep violet), income
# sage, and so on; "white", the brightest text on dark, is the near-black there.
LIGHT_PALETTE: dict[str, str] = {
    # The VS Code light theme's own colours (the user's choice 2026-12-14, after a cream page):
    # its editor paper for the page, its chrome (sidebar, panels) for the cards, its border.
    "bg": "#faf8f5",
    "surface": "#f1eeea",
    "border": "#e3ded8",
    "text": "#2b2b30",
    "muted": "#6b6b73",
    "white": "#141417",
    # palette-light.js's #c2416b is 4.3:1 on the cards; account names need 4.5, so a touch deeper, same hue.
    "pink": "#ba3d66",
    "pinkDim": "#a8506a",
    "lavender": "#7348b8",  # deep.violet
    "sage": "#46733a",
    "peach": "#a9532a",  # deep.apricot
    "mint": "#2a7059",
    # palette-light.js's ochre (#86620f) is all but amber's twin in the colour menu; a yellower one, as
    # butter is beside amber in the dark look.
    "butter": "#756c12",
    "amber": "#8f6200",
    "red": "#c62f3d",
    # Dashboard-only, as in the dark look: a deeper sky blue, the same hue (the user's choice,
    # 2026-12-09: Rent & utilities and savings stay blue), and a violet deeper than lavender.
    "sky": "#3a6aa6",
    "violet": "#5a3a9a",
}
PALETTES: dict[Mode, dict[str, str]] = {"dark": DARK_PALETTE, "light": LIGHT_PALETTE}
PALETTE = DARK_PALETTE  # the startup default; code that draws reads current().palette
_p = PALETTE

# Account colours: each account's name under the net worth and on its Accounts card is drawn in the colour the user chose for
# it from ACCOUNT_COLORS (the Accounts page's menu; in money/account_colors.py so db can check a name
# without the theme), or else in its type's default (the user's choices, 2026-12-01). Every one reads
# on the surface (a test checks).
ACCOUNT_COLOR_LABELS: dict[str, str] = {
    "lavender": "Lavender", "violet": "Violet", "pink": "Pink", "pinkDim": "Dusty pink", "red": "Red",
    "peach": "Peach", "amber": "Amber", "butter": "Butter", "sage": "Sage", "mint": "Mint", "sky": "Sky blue",
}
DEFAULT_ACCOUNT_COLOR: dict[str, str] = {
    "checking": "lavender", "savings": "sky", "credit": "sage", "investment": "violet",
}


def account_color_name(account_type: str, chosen: str | None) -> str | None:
    """The name of the colour an account wears: `chosen` (its accounts.color) when that's in the menu,
    else its type's default, so a name since dropped from the menu, or a typo, falls back too. None
    for an unknown type without a usable choice."""
    return chosen if chosen in ACCOUNT_COLORS else DEFAULT_ACCOUNT_COLOR.get(account_type)


def account_color(account_type: str, chosen: str | None) -> str:
    """The hex an account wears (see account_color_name). An unknown type without a usable choice is
    muted gray."""
    name = account_color_name(account_type, chosen)
    p = palette()
    return p[name] if name else p["muted"]


# Hidden from sight but still read out by a screen reader (display: none would silence it too).
_VISUALLY_HIDDEN = "position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap;"


def account_color_css(account_id: int, current: str) -> str:
    """The CSS for an account's card that wears its colour (the Accounts page draws it in a <style>):
    the card's name (the h3 in its heading-<id> row) in `current` (an ACCOUNT_COLORS name), as under
    the net worth, instead of the pink of every other heading; and the colour box, the card's
    st.popover (key color-<id>), a small square filled with it. The box's menu's swatches (st.button,
    key color-<id>-<name>) are squares in their own colours, the account's own carrying a check.
    Streamlit puts a keyed widget's st-key-<key> class on its wrapper, so each rule reaches its own
    widget and nothing else. The labels (the box's, and each swatch's colour name) are hidden but read
    out; the tooltips show the names. A popover's menu opens in a portal outside .stApp, so the
    swatches' rules start at the popover body. Default is left as Streamlit draws a button there."""
    if current not in ACCOUNT_COLORS:
        raise ValueError(f'"{current}" is not an account colour. Use one of: {", ".join(ACCOUNT_COLORS)}.')
    _p = palette()
    aid = int(account_id)
    box = f'.stApp .st-key-color-{aid} [data-testid="stPopoverButton"]'
    swatch = {name: f'[data-testid="stPopoverBody"] .st-key-color-{aid}-{name}' for name in ACCOUNT_COLORS}
    buttons = ", ".join(f"{s} button" for s in swatch.values())
    labels = ", ".join(f'{s} [data-testid="stMarkdownContainer"]' for s in swatch.values())
    pointed = ", ".join(f"{s}:{state}" for s in (box, *(f"{s} button" for s in swatch.values()))
                        for state in ("hover", "focus-visible"))
    return "\n".join([
        f".stApp .st-key-heading-{aid} h3 {{ color: {_p[current]}; }}",  # outranks CSS's `.stApp h3`
        # Its ring (below) reaches 3px into the gap before the card's ⚙, which ends the row (CSS).
        f"{box} {{ width: 1.75rem; height: 1.75rem; min-height: 0; padding: 0; border-radius: 6px; "
        f"background: {_p[current]}; border: 1px solid {_p[current]}; }}",
        f"{box} > div {{ {_VISUALLY_HIDDEN} }}",  # its label ("Colour: …") and the popover's chevron
        f"{buttons} {{ width: 2rem; height: 2rem; min-height: 0; padding: 0; border-radius: 6px; color: {_p['bg']}; }}",
        f"{labels} {{ {_VISUALLY_HIDDEN} }}",
        *(f"{s} button {{ background: {_p[name]}; border: 1px solid {_p[name]}; }}" for name, s in swatch.items()),
        # Pointed at or tabbed to: a cherry blossom ring, like a card's border on hover.
        f"{pointed} {{ outline: 1px solid {_p['pinkDim']}; outline-offset: 2px; }}",
    ])


def _series(p: dict[str, str]) -> dict[str, str]:
    """Meaning stays fixed across every chart, and across both looks."""
    return {
        "income": p["sage"],
        "housing": p["sky"],  # rent & utilities
        "spending": p["pink"],
        "investing": p["lavender"],
        "net": p["text"],
    }


def _categorical(p: dict[str, str]) -> tuple[str, ...]:
    # Sky stands in for butter (the user's choice, 2026-11-30: no yellow in any graph). Separation is
    # no worse than with butter: the weakest adjacent pair is still peach/sage (dataviz validator).
    return (p["pink"], p["lavender"], p["sage"], p["peach"], p["mint"], p["sky"], p["pinkDim"])


SERIES = _series(_p)
# Point-in-time figures (balances on a day, not sums over a period).
NET_WORTH = _p["pink"]  # the user's choice: the Overview's net worth is cherry blossom pink
INVESTMENT_VALUE = _p["mint"]  # a color no other Overview tile wears
CATEGORICAL = _categorical(_p)
OTHER = _p["muted"]  # a breakdown's folded tail, "Other"
FONT_STACK = '"Segoe UI", system-ui, sans-serif'
# The site's code font, as the web demo's loading screen uses it (tools/build_web_demo.py's #loading).
# The app serves its own copy (static/fonts, .streamlit/config.toml's enableStaticServing) under a
# name of its own, so nothing is fetched from elsewhere; the web demo, which can't serve static/,
# gets IBM Plex Mono from its page instead, the next name in the stack.
MONO_FONT = "NS Plex Mono"
MONO_FONT_URL = "/app/static/fonts/ibm-plex-mono-latin-400.woff2"
MONO_STACK = f'"{MONO_FONT}", "IBM Plex Mono", Consolas, monospace'


def _callout_colors(p: dict[str, str]) -> dict[str, str]:
    return {"note": p["pink"], "warn": p["amber"], "error": p["red"]}


# The sidebar rests as a rail of page icons and opens over the page on hover (the user's request,
# 2026-11-30). Open, it's Streamlit 1.67's default sidebar width (its theme's defaultSidebarWidth).
SIDEBAR_RAIL = "3.5rem"  # 56px: a page icon centred, with room for the current page's highlight
SIDEBAR_OPEN = "18.75rem"


def _sidebar_shadow(p: dict[str, str]) -> str:
    # A soft cherry blossom glow rather than a black shadow, which wouldn't show on the near-black page.
    return f"0.5rem 0 1.5rem -0.5rem {p['pinkDim']}40"


SIDEBAR_SHADOW = _sidebar_shadow(_p)
THEME_TOGGLE_KEY = "theme-toggle"
ACCOUNT_KEY = "my-account"  # app.py's My account placeholder, placed like the toggle and faded

# Every selector starts with .stApp and every custom class with ns-, so these rules
# never leak outside the app or collide with Streamlit's own class names.
_CSS = Template(
    """
@font-face { font-family: "$mono_font"; src: url("$mono_url") format("woff2"); font-weight: 400;
  font-style: normal; font-display: swap; }
.stApp { font-family: $font; line-height: 1.6; }
.stApp h1 { font-size: 2.2rem; font-weight: 300; color: $pink; letter-spacing: 0; }
.stApp h2 { font-size: 1.2rem; font-weight: 600; color: $pink; letter-spacing: 0; }
.stApp h3 { color: $pink; letter-spacing: 0; }
/* The donut's slices let the pointer through to the click targets over them (charts._donut_targets):
   Plotly can't select a pie slice, and Streamlit hears clicks only as selections. */
.stApp .pielayer, .stApp .pielayer * { pointer-events: none !important; }
/* The Breakdown's table and chart titles (Purchases, Totals): a step below the section's own header. */
.stApp .st-key-breakdown_items_head h3,
.stApp .st-key-breakdown_chart_head h3 { font-size: 1rem; font-weight: 600; padding: 0; }
.stApp [data-testid="stNavSectionHeader"] p { color: $pink; }
/* A section title (Dashboard, Data) collapses its section on a click in Streamlit 1.67, and its pages
   stop rendering: in the rail that empties it with nothing to show why. So an open section's title
   takes no clicks, at every width, and the arrow goes. A title alone in its section belongs to one
   collapsed earlier (Streamlit remembers that in the browser) and keeps its click, to open it again. */
.stApp [data-testid="stNavSectionHeader"]:not(:only-child) { pointer-events: none; }
.stApp [data-testid="stNavSectionHeader"] > div:has([data-testid="stIconMaterial"]) { display: none; }
.stApp [data-testid="stSidebarNavLink"][aria-current="page"] p,
.stApp [data-testid="stSidebarNavLink"][aria-current="page"] [data-testid="stIconMaterial"] { color: $pink; }
/* money/serve.py keeps the page hidden on a dark background until this CSS is in, so the browser
   never shows Streamlit's white loading skeleton first; this shows it. */
#root { visibility: visible !important; animation: none !important; }
/* The sidebar's slot in the page's row stays rail-wide whatever Streamlit says (it sets the width
   inline, as its sidebar is resizable, and slides a collapsed one away), so the main column never
   moves: the panel inside is what widens, over the page. Below 768px Streamlit's own mobile sidebar
   takes over, with its own buttons. */
@media (min-width: 768px) {
  /* No slide either: Streamlit first draws its sidebar 300px wide and eases it to this width, which
     showed as the wide sidebar shrinking on every load. The panel inside still eases open on hover. */
  .stApp [data-testid="stSidebar"] {
    width: $rail !important; min-width: $rail !important; max-width: $rail !important;
    transform: none !important; box-shadow: none; transition: none !important;
  }
  .stApp [data-testid="stSidebarContent"] {
    position: absolute; top: 0; left: 0; width: $rail; height: 100%; padding: 0 0.75rem;
    overflow-x: hidden; overflow-y: auto; scrollbar-gutter: auto;
    background: $bg; border-right: 1px solid $border;
    transition: width $ease, border-color $ease, box-shadow $ease;
  }
  /* Keyboard focus opens it too, but not mouse focus: Chrome focuses a link you click, and that
     would hold the sidebar open after you pick a page and move back to it. */
  .stApp [data-testid="stSidebar"]:hover [data-testid="stSidebarContent"],
  .stApp [data-testid="stSidebar"]:focus-within:has(:focus-visible) [data-testid="stSidebarContent"] {
    width: $sidebar_open; border-right-color: $pinkDim; box-shadow: $sidebar_shadow;
  }
  /* In the rail only the icons show. The rest fades rather than going away, so nothing moves. */
  .stApp [data-testid="stNavSectionHeader"],
  .stApp [data-testid="stSidebarNavLink"] [data-testid="stMarkdownContainer"],
  .stApp .st-key-$toggle [data-testid="stMarkdownContainer"],
  .stApp .st-key-$account [data-testid="stMarkdownContainer"] { opacity: 0; transition: opacity $ease; }
  .stApp [data-testid="stSidebar"]:hover [data-testid="stNavSectionHeader"],
  .stApp [data-testid="stSidebar"]:hover [data-testid="stSidebarNavLink"] [data-testid="stMarkdownContainer"],
  .stApp [data-testid="stSidebar"]:hover .st-key-$toggle [data-testid="stMarkdownContainer"],
  .stApp [data-testid="stSidebar"]:hover .st-key-$account [data-testid="stMarkdownContainer"],
  .stApp [data-testid="stSidebar"]:focus-within:has(:focus-visible) [data-testid="stNavSectionHeader"],
  .stApp [data-testid="stSidebar"]:focus-within:has(:focus-visible) [data-testid="stSidebarNavLink"] [data-testid="stMarkdownContainer"],
  .stApp [data-testid="stSidebar"]:focus-within:has(:focus-visible) .st-key-$toggle [data-testid="stMarkdownContainer"],
  .stApp [data-testid="stSidebar"]:focus-within:has(:focus-visible) .st-key-$account [data-testid="stMarkdownContainer"] {
    opacity: 1;
  }
  /* The light/dark toggle sits at the bottom left, its icon in line with the page icons above. */
  .stApp .st-key-$toggle { position: absolute; left: 0.75rem; bottom: 1rem; width: max-content; }
  /* My account (app.py, on every version, the demos too) sits just above it, styled the same, faded:
     a placeholder that doesn't open yet. */
  .stApp .st-key-$account { position: absolute; left: 0.75rem; bottom: 3.5rem; width: max-content; }
  /* One behaviour, not two: no collapse («) or expand (») button, no drag-to-resize edge. */
  .stApp [data-testid="stSidebarCollapseButton"],
  .stApp [data-testid="stExpandSidebarButton"],
  .stApp [data-testid="stSidebar"] div:has(> [data-testid="stSidebarResizeHandle"]) { display: none; }
}
@media (prefers-reduced-motion: reduce) {
  .stApp [data-testid="stSidebar"],
  .stApp [data-testid="stSidebarContent"],
  .stApp [data-testid="stNavSectionHeader"],
  .stApp [data-testid="stSidebarNavLink"] [data-testid="stMarkdownContainer"],
  .stApp .st-key-$toggle [data-testid="stMarkdownContainer"],
  .stApp .st-key-$account [data-testid="stMarkdownContainer"] { transition: none; }
}
.stApp .ns-kpi {
  background: $surface; border: 1px solid $border; border-radius: 8px; padding: 18px 20px;
  box-shadow: none; transition: border-color $ease;
}
.stApp .ns-kpi:hover { border-color: $pinkDim; }
.stApp .ns-kpi-label { color: $muted; font-size: 0.85rem; }
.stApp .ns-kpi-value {
  color: var(--ns-accent); font-size: 1.75rem; font-weight: 300; line-height: 1.3;
  font-variant-numeric: tabular-nums;
}
.stApp [class*="st-key-card-"] {  /* st.container(key="card-...") */
  border-radius: 8px; padding: 18px 20px; box-shadow: none; transition: border-color $ease;
}
.stApp [class*="st-key-card-"]:hover { border-color: $pinkDim; }
/* An account card's first line (st.container key="heading-<id>"): its name, its colour box, its ⚙. A
   heading in a row loses the 0.75rem above it; this gives it back, less the 0.2rem Streamlit pulls
   every row up by (room for its children's focus rings), so the name sits where it did on its own. */
.stApp [class*="st-key-heading-"] { margin-top: 0.55rem; }
/* The card's ⚙ (st.popover key="settings-<id>"), after its colour box: the box's size, so the name's
   line is no taller than before (a popover's button is 2.5rem), showing only its gear (the popover's
   chevron is aria-hidden). It ends the heading row, which clips what spills past its edge (a
   horizontal container scrolls), so it keeps 3px on its right for its ring: 1px wide, 2px out, the
   colour box's ring. */
.stApp [class*="st-key-settings-"] [data-testid="stPopoverButton"] {
  width: 1.75rem; height: 1.75rem; min-height: 0; padding: 0; margin-right: 3px; justify-content: center;
}
.stApp [class*="st-key-settings-"] [data-testid="stPopoverButton"] div[aria-hidden="true"] { display: none; }
/* Streamlit pulls a popover button's label 5px towards its chevron (margin-right: -5px on the
   label's wrapper, the button's one child): with the chevron gone, that put the gear 2.5px right of
   centre. Without the margin it sits in the middle of its square. */
.stApp [class*="st-key-settings-"] [data-testid="stPopoverButton"] > div:first-child { margin: 0; }
.stApp [class*="st-key-settings-"] [data-testid="stPopoverButton"]:hover,
.stApp [class*="st-key-settings-"] [data-testid="stPopoverButton"]:focus-visible {
  outline: 1px solid $pinkDim; outline-offset: 2px;
}
.stApp .ns-account-meta { color: $muted; font-size: 0.9rem; }
.stApp .ns-account-balance { color: $muted; font-size: 0.9rem; margin: 0.4rem 0 0.25rem; }
.stApp .ns-account-balance-value { color: $text; font-size: 1.4rem; font-weight: 300; margin: 0 0.45rem; }
.stApp .ns-kpi-note { color: $muted; font-size: 0.8rem; margin-top: 2px; font-variant-numeric: tabular-nums; }
.stApp .ns-kpi-sm { padding: 12px 16px; }
.stApp .ns-kpi-sm .ns-kpi-value {
  font-size: 1.25rem; font-weight: 400; font-variant-numeric: normal;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.stApp .ns-kpi-swatch {
  display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 8px;
  vertical-align: 0.1em;
}
.stApp .ns-kpi-price { width: fit-content; min-width: 18rem; margin-bottom: 0.75rem; }
.stApp .ns-kpi-price .ns-kpi-value { font-size: 2.25rem; line-height: 1.25; font-variant-numeric: normal; }
.stApp .ns-change { font-size: 0.95rem; margin-top: 2px; }
.stApp .ns-change-up { color: $sage; }
.stApp .ns-change-down { color: $red; }
.stApp .ns-change-flat { color: $muted; }
.stApp .ns-hero {
  background: $surface; border: 1px solid $border; border-radius: 8px; padding: 18px 24px;
  margin: 0.25rem 0 0.5rem; box-shadow: none; transition: border-color $ease;
}
.stApp .ns-hero:hover { border-color: $pinkDim; }
.stApp .ns-hero-label { color: $muted; font-size: 0.95rem; }
.stApp .ns-hero-value { color: var(--ns-accent); font-size: 3rem; font-weight: 300; line-height: 1.2; }
.stApp .ns-hero-note { color: $muted; font-size: 0.9rem; }
/* Each account under the net worth: a small ledger as wide as its longest line, at least 20rem (the
   box spans the page, and amounts out at its far edge would sit too far from their names), names
   muted on the left (the Overview draws each in its account's colour, inline), amounts right-aligned
   in one column with lined-up digits. */
.stApp .ns-hero-rows {
  display: grid; grid-template-columns: minmax(0, 1fr) auto; column-gap: 2.5rem; row-gap: 0.1rem;
  align-items: baseline; width: fit-content; min-width: min(20rem, 100%); max-width: 100%;
  border-top: 1px solid $border; margin-top: 0.5rem; padding-top: 0.5rem;
}
.stApp .ns-hero-row { display: contents; }
.stApp .ns-hero-row-name { color: $muted; font-size: 0.9rem; overflow-wrap: anywhere; }
.stApp .ns-hero-row-amount {
  color: $text; font-size: 0.9rem; text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums;
}
.stApp .ns-hero-rows + .ns-hero-note { margin-top: 0.5rem; }
.stApp .ns-kpi-grid { container-type: inline-size; margin-bottom: 0.75rem; }
.stApp .ns-kpi-row { display: grid; grid-template-columns: repeat(var(--ns-cols), minmax(0, 1fr)); gap: 1rem; }
.stApp .ns-kpi-row .ns-kpi { container-type: inline-size; }
.stApp .ns-kpi-row .ns-kpi-value { font-size: clamp(1.1rem, 19cqi, 1.75rem); white-space: nowrap; }
@container (max-width: 60rem) {
  .stApp .ns-kpi-row { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@container (max-width: 26rem) {
  .stApp .ns-kpi-row { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
/* The Overview's tiles as keyed Streamlit containers (Overview.tile_grid), laid out like ns-kpi-row,
   each with an invisible button over it: a click anywhere on a tile opens its popup. */
.stApp .st-key-kpi_wrap { container-type: inline-size; margin-bottom: 0.75rem; }
.stApp .st-key-kpi_tiles {
  display: grid !important; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 1rem; align-items: stretch !important;
}
.stApp .st-key-kpi_tiles > * { width: auto !important; min-width: 0; }
@container (max-width: 60rem) {
  .stApp .st-key-kpi_tiles { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@container (max-width: 26rem) {
  .stApp .st-key-kpi_tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.stApp [class*="st-key-kpi_tile_"] { position: relative; gap: 0; height: 100%; }
.stApp [class*="st-key-kpi_tile_"] .ns-kpi { container-type: inline-size; height: 100%; }
.stApp [class*="st-key-kpi_tile_"] .ns-kpi-value { font-size: clamp(1.1rem, 19cqi, 1.75rem); white-space: nowrap; }
/* Every tile as tall as the row's tallest: each wrapper down to the tile fills its cell. */
.stApp [class*="st-key-kpi_tile_"] .stElementContainer:has(.ns-kpi),
.stApp [class*="st-key-kpi_tile_"] .stMarkdown,
.stApp [class*="st-key-kpi_tile_"] .stMarkdown > div,
.stApp [class*="st-key-kpi_tile_"] [data-testid="stMarkdownContainer"] { height: 100%; margin-bottom: 0; }
.stApp [class*="st-key-kpi_open_"] { position: absolute; inset: 0; z-index: 1; margin: 0; }
.stApp [class*="st-key-kpi_open_"] div { height: 100%; }  /* the button's wrappers, so it covers the whole tile */
.stApp [class*="st-key-kpi_open_"] button {
  width: 100%; height: 100%; opacity: 0; cursor: pointer; padding: 0; border: 0; min-height: 0;
}
.stApp [class*="st-key-kpi_tile_"]:hover .ns-kpi { border-color: $pinkDim; }
.stApp [class*="st-key-kpi_tile_"]:has(button:focus-visible) .ns-kpi { outline: 2px solid $pink; outline-offset: 2px; }
/* Holdings: a summary box (label left, amount right, one row each) with a grid of small tiles to its
   right, one per position, each tile's left edge sage or red by the day's change (the ▲/▼ and the
   sign say it too). On a narrow page the tiles drop below the box. */
.stApp .ns-holdings {
  display: flex; flex-wrap: wrap; align-items: flex-start; gap: 0.6rem; margin: 0.25rem 0 0.75rem;
}
.stApp .ns-holdings-summary {
  display: grid; grid-template-columns: auto auto; column-gap: 1.25rem; row-gap: 0.15rem;
  background: $surface; border: 1px solid $border; border-radius: 8px; padding: 10px 14px;
  flex: 0 0 auto; font-variant-numeric: tabular-nums;
}
/* The Portfolio's value box atop the summary (holdings_head_html): the old price tile's lines. */
.stApp .ns-hs-head {
  grid-column: 1 / -1; border-bottom: 1px solid $border; padding-bottom: 0.5rem; margin-bottom: 0.35rem;
}
.stApp .ns-hs-head .ns-kpi-value { font-size: 2.1rem; line-height: 1.25; font-variant-numeric: normal; }
.stApp .ns-hs-label { color: $muted; font-size: 0.85rem; white-space: nowrap; }
.stApp .ns-hs-value { color: $text; font-size: 0.95rem; text-align: right; white-space: nowrap; }
.stApp .ns-hs-value.ns-hs-big { font-size: 1.15rem; }
/* The tiles: one row, largest first; what doesn't fit scrolls sideways (no arrows: the user's call,
   2026-12-13). Its thin scrollbar shows only while the pointer is on the row (or a tile has focus):
   CSS can't tell when a row is being scrolled; touch screens show theirs only while swiping. */
.stApp .ns-holding-grid {
  display: flex; gap: 0.5rem; flex: 1 1 20rem; min-width: 0;
  overflow-x: auto; scrollbar-width: thin;
  scrollbar-color: transparent transparent; transition: scrollbar-color $ease; padding-bottom: 6px;
}
.stApp .ns-holding-grid:hover, .stApp .ns-holding-grid:focus-within { scrollbar-color: $pinkDim transparent; }
.stApp .ns-holding-grid > .ns-holding { flex: 0 0 12rem; }
.stApp .ns-holding {
  background: $surface; border: 1px solid $border; border-left: 3px solid var(--ns-edge, $border);
  border-radius: 8px; padding: 8px 10px; min-width: 0; transition: border-color $ease;
  font-variant-numeric: tabular-nums;
}
.stApp .ns-holding:hover { border-top-color: $pinkDim; border-right-color: $pinkDim; border-bottom-color: $pinkDim; }
.stApp .ns-holding-top { display: flex; justify-content: space-between; align-items: baseline; gap: 0.5rem; }
.stApp .ns-holding-symbol { color: $pink; font-weight: 600; font-size: 1rem; overflow-wrap: anywhere; }
.stApp .ns-holding-share { color: $muted; font-size: 0.8rem; white-space: nowrap; }
.stApp .ns-holding-name {
  color: $muted; font-size: 0.78rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.stApp .ns-holding-value { color: $text; font-size: 1.05rem; font-weight: 400; margin-top: 1px; }
.stApp .ns-holding-line { font-size: 0.78rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.stApp .ns-holding-qty { color: $muted; font-size: 0.75rem; margin-top: 2px; }
.stApp .ns-holding-muted .ns-holding-symbol { color: $muted; font-weight: 400; }
/* Recurring charges: three small tiles to a row (two, then one, on a narrow page), each with a thin
   left bar in its category's colour, the price and how often, then when it's next due. */
.stApp .ns-recurring-wrap { container-type: inline-size; margin: 0.25rem 0 0.5rem; }
.stApp .ns-recurring { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0.5rem; }
@container (max-width: 40rem) {
  .stApp .ns-recurring { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@container (max-width: 24rem) {
  .stApp .ns-recurring { grid-template-columns: minmax(0, 1fr); }
}
.stApp .ns-rec {
  background: $surface; border: 1px solid $border; border-left: 3px solid var(--ns-edge, $border);
  border-radius: 8px; padding: 8px 12px; min-width: 0; transition: border-color $ease;
  font-variant-numeric: tabular-nums;
}
.stApp .ns-rec:hover { border-top-color: $pinkDim; border-right-color: $pinkDim; border-bottom-color: $pinkDim; }
.stApp .ns-rec-top { display: flex; justify-content: space-between; align-items: baseline; gap: 0.5rem; }
.stApp .ns-rec-name {
  color: $text; font-weight: 600; font-size: 0.95rem; min-width: 0;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.stApp .ns-rec-price-change { color: $peach; font-size: 0.78rem; white-space: nowrap; }
.stApp .ns-rec-price { color: $text; font-size: 1rem; margin-top: 1px; }
.stApp .ns-rec-next { color: $muted; font-size: 0.78rem; margin-top: 2px; }
.stApp .ns-rec-next .ns-rec-soon { color: $text; }
/* To sort (Transactions): each merchant card's heading, its numbers muted beside it. */
.stApp .ns-sort-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.25rem 0.75rem; }
.stApp .ns-sort-name { color: $text; font-weight: 600; font-size: 1rem; overflow-wrap: anywhere; }
.stApp .ns-sort-meta { color: $muted; font-size: 0.85rem; font-variant-numeric: tabular-nums; }
.stApp .ns-sort-example {
  color: $muted; font-size: 0.8rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.stApp .ns-rec-summary { color: $muted; font-size: 0.9rem; margin: -0.25rem 0 0.5rem; }
/* Streamlit's own controls ease between states as the app's do ($ease). */
.stApp [data-testid="stButtonGroup"] button,
.stApp [data-baseweb="select"] > div,
.stApp [data-baseweb="radio"] div,
.stApp [data-testid="stExpander"] summary,
.stApp [data-testid="stSidebarNavLink"],
.stApp [data-baseweb="tab"],
.stApp [data-testid="stPopoverButton"] {
  transition: background-color $ease, border-color $ease, color $ease, box-shadow $ease;
}
@media (prefers-reduced-motion: reduce) {
  .stApp *, .stApp *::before, .stApp *::after { transition-duration: 0s !important; }
}
.stApp .ns-callout {
  background: $surface; border: 1px solid $border; border-left: 3px solid var(--ns-accent);
  border-radius: 8px; padding: 12px 16px; margin: 0.25rem 0 1rem; color: $text;
}
.stApp .ns-demo strong { color: $lavender; font-weight: 600; letter-spacing: 0.02em; }
.stApp .ns-practice strong { color: $sage; font-weight: 600; letter-spacing: 0.02em; }
.stApp .ns-demo-note { color: $muted; margin-left: 0.75rem; }
.stApp .stButton > button,
.stApp .stFormSubmitButton > button {
  background: $lavender; color: $bg; border: 1px solid $lavender; border-radius: 6px;
  transition: background-color $ease, border-color $ease;
}
.stApp .stButton > button:hover,
.stApp .stFormSubmitButton > button:hover {
  background: $pink; border-color: $pink; color: $bg;
}
.stApp .stButton > button:disabled,
.stApp .stButton > button:disabled:hover {
  background: $surface; border-color: $border; color: $muted; cursor: not-allowed;
}
/* Quiet buttons (type="tertiary": To sort's Skip, Hide, Show): text only, muted, cherry blossom
   when pointed at, so the one filled button on a card is the one that saves. */
.stApp .stButton > button[data-testid="stBaseButton-tertiary"],
.stApp .stButton > button[data-testid="stBaseButton-tertiary"]:hover {
  background: transparent; border-color: transparent; color: $muted; padding: 0.25rem 0.5rem;
}
.stApp .stButton > button[data-testid="stBaseButton-tertiary"]:hover,
.stApp .stButton > button[data-testid="stBaseButton-tertiary"]:focus-visible { color: $pink; }
/* The light/dark toggle is quiet like a page link, not a filled button: its icon in the text colour,
   cherry blossom when pointed at. */
.stApp .st-key-$toggle .stButton button,
.stApp .st-key-$toggle .stButton button:hover,
.stApp .st-key-$account .stButton button,
.stApp .st-key-$account .stButton button:hover {
  background: transparent; border-color: transparent; padding: 0.25rem 0.5rem; width: max-content;
  justify-content: flex-start; white-space: nowrap;
}
.stApp .st-key-$toggle .stButton button, .stApp .st-key-$account .stButton button { color: $text; }
.stApp .st-key-$toggle .stButton button:hover,
.stApp .st-key-$toggle .stButton button:focus-visible,
.stApp .st-key-$account .stButton button:hover,
.stApp .st-key-$account .stButton button:focus-visible { color: $pink; }
.stApp .st-key-$account .stButton button:disabled { opacity: 0.4; cursor: default; color: $text; }
"""
)


# Every hover and selection change eases in over a quarter second (the user's call 2026-12-13:
# slightly smoother than the 0.15s it was).
EASE = "0.25s cubic-bezier(0.22, 1, 0.36, 1)"


def _css(p: dict[str, str]) -> str:
    return _CSS.substitute(**p, ease=EASE, font=FONT_STACK, mono_font=MONO_FONT, mono_url=MONO_FONT_URL, rail=SIDEBAR_RAIL, sidebar_open=SIDEBAR_OPEN,
                           sidebar_shadow=_sidebar_shadow(p), toggle=THEME_TOGGLE_KEY,
                           account=ACCOUNT_KEY)


CSS = _css(_p)


def night_sakura_template(_p: dict[str, str] = DARK_PALETTE) -> go.layout.Template:
    axis = dict(
        gridcolor=_p["border"],
        linecolor=_p["border"],
        zerolinecolor=_p["border"],
        tickcolor=_p["border"],
        tickfont=dict(color=_p["text"]),
        title=dict(font=dict(color=_p["muted"])),
    )
    sequential = [[0, _p["border"]], [1, _p["pink"]]]
    return go.layout.Template(
        layout=go.Layout(
            paper_bgcolor=_p["surface"],
            plot_bgcolor=_p["surface"],
            font=dict(family=FONT_STACK, color=_p["text"], size=13),
            title=dict(font=dict(color=_p["white"])),
            colorway=list(_categorical(_p)),
            xaxis=axis,
            yaxis=axis,
            legend=dict(font=dict(color=_p["text"]), bgcolor="rgba(0,0,0,0)"),
            hoverlabel=dict(bgcolor=_p["bg"], bordercolor=_p["pinkDim"], font=dict(color=_p["white"], family=FONT_STACK)),
            # Plotly's default colorscales contain blue; replace them.
            colorscale=dict(
                sequential=sequential,
                sequentialminus=sequential,
                diverging=[[0, _p["sage"]], [0.5, _p["border"]], [1, _p["pink"]]],
            ),
        )
    )


def _streamlit_theme(mode: Mode, p: dict[str, str]) -> dict[str, Any]:
    """The [theme] options Streamlit draws its own widgets with (inputs, the data editor's grid,
    menus). .streamlit/config.toml holds the dark ones (a test keeps them equal)."""
    return {
        "theme.base": mode,
        "theme.primaryColor": p["pink"],
        "theme.backgroundColor": p["bg"],
        "theme.secondaryBackgroundColor": p["surface"],
        "theme.textColor": p["text"],
        "theme.linkColor": p["pink"],
        "theme.borderColor": p["border"],
        "theme.baseRadius": "6px",
        "theme.font": "Segoe UI, system-ui, sans-serif",
        "theme.chartCategoricalColors": list(_categorical(p)),
        # Streamlit's basic palette: no blue anywhere, so blue maps to lavender.
        "theme.blueColor": p["lavender"],
        "theme.greenColor": p["sage"],
        "theme.redColor": p["red"],
        "theme.yellowColor": p["butter"],
        "theme.orangeColor": p["amber"],
        "theme.violetColor": p["lavender"],
        "theme.sidebar.backgroundColor": p["bg"],
    }


@dataclass(frozen=True)
class Look:
    """Everything one mode draws with."""

    mode: Mode
    palette: dict[str, str]
    series: dict[str, str]
    categorical: tuple[str, ...]
    net_worth: str
    investment_value: str
    other: str
    callout_colors: dict[str, str]
    css: str
    template: go.layout.Template
    streamlit: dict[str, Any]


def _look(mode: Mode) -> Look:
    p = PALETTES[mode]
    return Look(
        mode=mode, palette=p, series=_series(p), categorical=_categorical(p), net_worth=p["pink"],
        investment_value=p["mint"], other=p["muted"], callout_colors=_callout_colors(p), css=_css(p),
        template=night_sakura_template(p), streamlit=_streamlit_theme(mode, p),
    )


LOOKS: dict[Mode, Look] = {mode: _look(mode) for mode in MODES}
_MODE_STATE = "ns-theme"  # session state: the mode this run draws in, set by apply_theme
_META_KEY = "theme"  # the database's meta table: the mode the user last picked
_PICKED = "ns-theme-picked"  # session state: a toggle click's mode, until apply_theme stores it


def current() -> Look:
    """The look this run draws in. Outside a Streamlit run (tests, scripts), or before apply_theme
    has run, the dark one."""
    if get_script_run_ctx() is None:
        return LOOKS["dark"]
    mode = st.session_state.get(_MODE_STATE, "dark")
    return LOOKS[mode if mode in LOOKS else "dark"]


def palette() -> dict[str, str]:
    return current().palette


def stored_mode(conn) -> Mode:
    """The mode the user last picked, dark when there's none (or something unexpected)."""
    from money import db

    mode = db.get_meta(conn, _META_KEY)
    return mode if mode in MODES else "dark"


def register_plotly_template(look: Look | None = None) -> None:
    """Make `look`'s template (the current look's when None) plotly's default."""
    pio.templates["night_sakura"] = (look or current()).template
    pio.templates.default = "night_sakura"


def _sync_streamlit_theme(look: Look) -> bool:
    """Set Streamlit's [theme] options to `look`'s; True when any of them changed. The config is the
    server's, so every open tab follows on its next run (a single-user app, and the real app and
    money demo are separate servers)."""
    changed = False
    for key, value in look.streamlit.items():
        if st_config.get_option(key) != value:
            st_config.set_option(key, value)
            changed = True
    return changed


def _toggle(to: Mode) -> None:
    """The toggle's click: note the other mode; apply_theme stores it in the run the click starts.
    Not stored here: a click handler runs before app.py, so before login_ui.gate() has made the
    signed-in account's database this run's, and it wrote to the plain data/money.db instead (the
    toggle did nothing on the live app, 2026-12-17)."""
    st.session_state[_PICKED] = to


def early_css() -> None:
    """The look's CSS, as the very first thing app.py draws, before the login, the database or the
    sidebar: until it's in, Streamlit shows its own sidebar open at full width, and the page would
    flash that layout before the icon rail (the user's report, 2026-12-14). The look is the one
    Streamlit's theme is set to (theme.base), which apply_theme keeps in step with the stored mode,
    rerunning at once when it changes, so the rerun draws the right one."""
    mode: Mode = "light" if st_config.get_option("theme.base") == "light" else "dark"
    st.markdown(f"<style>{LOOKS[mode].css}</style>", unsafe_allow_html=True)


def apply_theme(conn) -> None:
    """app.py calls this on every run, after early_css (which drew the CSS) and before the launch
    sync and the page. The pages don't call it again.

    It draws in the mode stored in `conn`'s database. When Streamlit's own theme isn't that mode
    yet (just after the toggle, or the first run after a restart in light mode) it sets it and
    reruns at once: Streamlit sends its theme at the start of a run, so only the next run carries it,
    and early_css with it."""
    from money import db

    if (picked := st.session_state.pop(_PICKED, None)) in MODES:
        with conn:
            db.set_meta(conn, _META_KEY, picked)
    look = LOOKS[stored_mode(conn)]
    if _sync_streamlit_theme(look):
        st.rerun()
    st.session_state[_MODE_STATE] = look.mode
    register_plotly_template(look)
    theme_toggle(look.mode)


def theme_toggle(mode: Mode) -> None:
    """The button at the bottom left of the sidebar that switches to the other look."""
    other: Mode = "light" if mode == "dark" else "dark"
    st.sidebar.button(
        f"{other.capitalize()} theme",
        key=THEME_TOGGLE_KEY,
        icon=":material/light_mode:" if other == "light" else ":material/dark_mode:",
        on_click=_toggle,
        args=(other,),
    )


def kpi_tile(
    label: str, value: str, color: str, note: str | None = None, *, small: bool = False, swatch: str | None = None,
    extra: str | None = None,
) -> str:
    """A stat tile. `small` is the compact second row; `swatch` puts a chart color's square before
    the value, tying it to the slice or bar that wears that color; `extra` is a second muted line
    under the note (Spending's Money out)."""
    note_html = "".join(f'<div class="ns-kpi-note">{html.escape(n)}</div>' for n in (note, extra) if n)
    swatch_html = (
        f'<span class="ns-kpi-swatch" aria-hidden="true" style="background:{html.escape(swatch)}"></span>'
        if swatch
        else ""
    )
    classes = "ns-kpi ns-kpi-sm" if small else "ns-kpi"
    return (
        f'<div class="{classes}" style="--ns-accent:{html.escape(color)}">'
        f'<div class="ns-kpi-label">{html.escape(label)}</div>'
        f'<div class="ns-kpi-value">{swatch_html}{html.escape(value)}</div>'
        f"{note_html}"
        "</div>"
    )


_CHANGE = {"up": ("ns-change-up", "▲ "), "down": ("ns-change-down", "▼ "), None: ("ns-change-flat", "")}


def price_tile(
    label: str, value: str, color: str, change: str, direction: Literal["up", "down"] | None, note: str | None = None
) -> str:
    """A kpi_tile card the way a trading app shows a price: a bigger value, then its change (sage and
    ▲ up, red and ▼ down; the glyph and the sign in `change` carry it too, never color alone), then
    a muted note."""
    css_class, glyph = _CHANGE[direction]
    glyph_html = f'<span aria-hidden="true">{glyph}</span>' if glyph else ""
    note_html = f'<div class="ns-kpi-note">{html.escape(note)}</div>' if note else ""
    return (
        f'<div class="ns-kpi ns-kpi-price" style="--ns-accent:{html.escape(color)}">'
        f'<div class="ns-kpi-label">{html.escape(label)}</div>'
        f'<div class="ns-kpi-value">{html.escape(value)}</div>'
        f'<div class="ns-change {css_class}">{glyph_html}{html.escape(change)}</div>'
        f"{note_html}"
        "</div>"
    )


def kpi_row(tiles: list[str]) -> str:
    """kpi_tile()s side by side in one row; on a narrow page they wrap into rows of three (then two)
    instead of squeezing, and each value shrinks with its tile rather than wrapping."""
    return f'<div class="ns-kpi-grid"><div class="ns-kpi-row" style="--ns-cols:{len(tiles)}">{"".join(tiles)}</div></div>'


def _changed(text: str, direction: str | None) -> str:
    """A gain or loss: sage and ▲ up, red and ▼ down, muted flat; the sign in `text` says it too."""
    css_class, glyph = _CHANGE[direction]
    glyph_html = f'<span aria-hidden="true">{glyph}</span>' if glyph else ""
    return f'<span class="{css_class}">{glyph_html}{html.escape(text)}</span>'


def holdings_head_html(label: str, value: str, color: str, change: str, direction: Literal["up", "down"] | None,
                       note: str | None = None) -> str:
    """The Portfolio's value box, as price_tile draws it (label, a big value, its change, a muted
    note), for the top of the holdings' summary box."""
    note_html = f'<div class="ns-kpi-note">{html.escape(note)}</div>' if note else ""
    return (
        f'<div class="ns-hs-head" style="--ns-accent:{html.escape(color)}">'
        f'<div class="ns-kpi-label">{html.escape(label)}</div>'
        f'<div class="ns-kpi-value">{html.escape(value)}</div>'
        f'<div class="ns-change">{_changed(change, direction)}</div>'
        f"{note_html}</div>"
    )


def holdings_summary_html(rows: Sequence[tuple[str, str, str | None]], head: str = "") -> str:
    """The holdings' summary box: (label, amount, direction) rows, label muted on the left, amount on
    the right; a direction ("up", "down") colours the amount as a change and adds its ▲/▼. The first
    row (the value) is a little bigger, unless there's a `head`. `head` (holdings_head_html) goes above the rows."""
    cells = [head] if head else []
    for i, (label, amount, direction) in enumerate(rows):
        big = " ns-hs-big" if i == 0 and not head else ""
        shown = _changed(amount, direction) if direction else html.escape(amount)
        cells.append(f'<span class="ns-hs-label">{html.escape(label)}</span>'
                     f'<span class="ns-hs-value{big}">{shown}</span>')
    return f'<div class="ns-holdings-summary">{"".join(cells)}</div>'


def holding_tile_html(symbol: str, name: str, value: str, share: str,
                      changes: Sequence[tuple[str, str | None]] = (), detail: str = "",
                      edge: str | None = None, muted: bool = False) -> str:
    """One position's tile: its symbol and share of the whole, its name, its value, then each change
    line (text, direction) and a muted detail line (shares and price). `edge` is "up" or "down": the
    left edge in sage or red (None: the border's colour)."""
    p = palette()
    edge_color = {"up": p["sage"], "down": p["red"]}.get(edge or "")
    style = f' style="--ns-edge:{edge_color}"' if edge_color else ""
    classes = "ns-holding ns-holding-muted" if muted else "ns-holding"
    lines = "".join(f'<div class="ns-holding-line">{_changed(text, direction)}</div>' for text, direction in changes)
    detail_html = f'<div class="ns-holding-qty">{html.escape(detail)}</div>' if detail else ""
    return (
        f'<div class="{classes}"{style}>'
        f'<div class="ns-holding-top"><span class="ns-holding-symbol">{html.escape(symbol)}</span>'
        f'<span class="ns-holding-share">{html.escape(share)}</span></div>'
        f'<div class="ns-holding-name" title="{html.escape(name)}">{html.escape(name)}</div>'
        f'<div class="ns-holding-value">{html.escape(value)}</div>'
        f"{lines}{detail_html}"
        "</div>"
    )


def holding_grid_html(tiles: Sequence[str]) -> str:
    return f'<div class="ns-holding-grid">{"".join(tiles)}</div>'


# While the pointer is on a holdings row, the mouse wheel scrolls it sideways (the user's call,
# 2026-12-13); at either end the wheel scrolls the page as usual, so it never traps it. One listener
# on the page (a flag stops a second), so it covers every row, also ones drawn later.
HOLDINGS_WHEEL_JS = """<script>
(() => {
  if (window.__nsHoldingsWheel) return;
  window.__nsHoldingsWheel = true;
  const still = matchMedia("(prefers-reduced-motion: reduce)");
  // Each row keeps where the wheel is sending it; every frame it closes a fifth of the gap, so it
  // glides and eases out, and a fast spin just sends it further.
  const glide = (row) => {
    const gap = row.__nsTarget - row.scrollLeft;
    if (Math.abs(gap) < 0.5 || still.matches) { row.scrollLeft = row.__nsTarget; row.__nsGliding = false; return; }
    row.scrollLeft += gap * 0.2;
    requestAnimationFrame(() => glide(row));
  };
  document.addEventListener("wheel", (e) => {
    const row = e.target.closest && e.target.closest(".ns-holding-grid");
    if (!row || e.ctrlKey || Math.abs(e.deltaX) > Math.abs(e.deltaY)) return;
    const room = row.scrollWidth - row.clientWidth;
    if (room <= 0) return;
    const from = row.__nsGliding ? row.__nsTarget : row.scrollLeft;
    const step = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
    if ((step < 0 && from <= 0) || (step > 0 && from >= room - 1)) return;
    e.preventDefault();
    row.__nsTarget = Math.max(0, Math.min(room, from + step));
    if (!row.__nsGliding) { row.__nsGliding = true; requestAnimationFrame(() => glide(row)); }
  }, { passive: false });
})();
</script>"""


def holdings_wheel(where=st) -> None:
    """Lets the mouse wheel scroll the holdings rows (HOLDINGS_WHEEL_JS). Where Streamlit can't run a
    script in the page, the rows still scroll with a trackpad, shift + wheel or their scrollbar."""
    try:
        where.html(HOLDINGS_WHEEL_JS, unsafe_allow_javascript=True)
    except TypeError:  # an older Streamlit without the option
        pass


def holdings_html(summary_html: str, grid_html: str) -> str:
    """The summary box with the tiles to its right (below it on a narrow page)."""
    return f'<div class="ns-holdings">{summary_html}{grid_html}</div>'


def recurring_tile_html(merchant: str, price: str, next_due: str, yearly: str, color: str,
                        price_change: str = "", due_soon: bool = False) -> str:
    """One recurring charge: the merchant (its category's colour on the left bar) and, when its last
    charge moved, the change in peach; the price and how often; then when it's next due (in the text
    colour when due soon) and its yearly cost, muted."""
    change = f'<span class="ns-rec-price-change">{html.escape(price_change)}</span>' if price_change else ""
    due_class = ' class="ns-rec-soon"' if due_soon else ""
    return (
        f'<div class="ns-rec" style="--ns-edge:{html.escape(color)}">'
        f'<div class="ns-rec-top"><span class="ns-rec-name" title="{html.escape(merchant)}">{html.escape(merchant)}</span>'
        f"{change}</div>"
        f'<div class="ns-rec-price">{html.escape(price)}</div>'
        f'<div class="ns-rec-next"><span{due_class}>{html.escape(next_due)}</span> · {html.escape(yearly)}</div>'
        "</div>"
    )


def recurring_grid_html(tiles: Sequence[str]) -> str:
    return f'<div class="ns-recurring-wrap"><div class="ns-recurring">{"".join(tiles)}</div></div>'


def recurring_summary_html(text: str) -> str:
    return f'<div class="ns-rec-summary">{html.escape(text)}</div>'


HeroRow = tuple[str, str] | tuple[str, str, str | None]


def hero_html(label: str, value: str, color: str, notes: list[str], rows: Sequence[HeroRow] = ()) -> str:
    """The one big figure a page leads with (the Overview's net worth), with muted notes under it.
    `rows` are (name, amount) lines drawn after the first note (the Overview's "as of"), under a
    thin line: the name on the left, muted, or in the row's third item, a colour (an account's), when
    it has one; the amount on the right. Any further notes follow them."""

    def note_html(text: str) -> str:
        return f'<div class="ns-hero-note">{html.escape(text)}</div>'

    def row_html(name: str, amount: str, name_color: str | None = None) -> str:
        style = f' style="color:{html.escape(name_color)}"' if name_color else ""
        return (
            f'<div class="ns-hero-row"><span class="ns-hero-row-name"{style}>{html.escape(name)}</span>'
            f'<span class="ns-hero-row-amount">{html.escape(amount)}</span></div>'
        )

    rows_html = '<div class="ns-hero-rows">' + "".join(row_html(*row) for row in rows) + "</div>" if rows else ""
    return (
        f'<div class="ns-hero" style="--ns-accent:{html.escape(color)}">'
        f'<div class="ns-hero-label">{html.escape(label)}</div>'
        f'<div class="ns-hero-value">{html.escape(value)}</div>'
        f"{''.join(note_html(n) for n in notes[:1])}{rows_html}{''.join(note_html(n) for n in notes[1:])}"
        "</div>"
    )


def loading_html(text: str) -> str:
    """A full-page loading screen like the web demo's while it starts: the text centred, in pink, in
    the site's code font, on the page's own background. Its trailing dots or ellipsis become "..."
    as the demo writes them. Inline styles, so it looks right before the theme's CSS is in."""
    p = palette()
    style = (
        "position:fixed;inset:0;z-index:1000;display:flex;align-items:center;justify-content:center;"
        f"padding:0 24px;background:{p['bg']};color:{p['pink']};"
        f"font:400 15px/1.5 {MONO_STACK.replace(chr(34), chr(39))};text-align:center"
    )
    shown = text.rstrip(".… ") + "..."
    return f'<div class="ns-loading" style="{style}">{html.escape(shown, quote=False)}</div>'


@contextmanager
def loading(text: str) -> Iterator[None]:
    """st.spinner's stand-in for the Plaid syncs: loading_html while the block runs, gone after."""
    box = st.empty()
    box.markdown(loading_html(text), unsafe_allow_html=True)
    try:
        yield
    finally:
        box.empty()


Kind = Literal["note", "warn", "error"]


def callout_html(text: str, kind: Kind = "note") -> str:
    """A themed stand-in for st.info / st.warning / st.error (st.info is blue)."""
    color = current().callout_colors[kind]
    return f'<div class="ns-callout" style="--ns-accent:{color}">{html.escape(text)}</div>'


def callout(text: str, kind: Kind = "note") -> None:
    st.markdown(callout_html(text, kind), unsafe_allow_html=True)


# mode → (its CSS class, its palette colour, its name, the muted line after it)
_MODE_BANNERS: dict[str, tuple[str, str, str, str]] = {
    "demo": ("ns-demo", "lavender", "Demo Data", "A made-up year: none of these accounts or people are real."),
    "practice": ("ns-practice", "sage", "Practice", "Plaid's test bank. Nothing here is real."),
}


def mode_banner_html(mode: str) -> str:
    """The banner app.py puts above every page when what's shown isn't the user's own money: "demo"
    in `money demo` (the user's request, 2026-12-03), in lavender so it doesn't read as one of the
    pink notes under it; "practice" in the Practice workspace (Plaid Sandbox), in sage."""
    css_class, color, name, note = _MODE_BANNERS[mode]
    # Escaped as element text, where quotes need no escaping: "Plaid's" keeps its apostrophe.
    return (
        f'<div class="ns-callout {css_class}" style="--ns-accent:{palette()[color]}">'
        f"<strong>{html.escape(name, quote=False)}</strong>"
        f'<span class="ns-demo-note">{html.escape(note, quote=False)}</span>'
        "</div>"
    )


def backup_banner_html(folder: str) -> str:
    """The banner above every page while the signed-in account's unencrypted copy from before
    accounts (money/migrate.py) is still on disk: in pink, as it asks for something."""
    note = f"Your data from before accounts is still in data/{folder}, unencrypted. Delete that folder once you've checked the app."
    return (
        f'<div class="ns-callout ns-backup" style="--ns-accent:{palette()["pink"]}">'
        "<strong>Old unencrypted copy</strong>"
        f'<span class="ns-demo-note">{html.escape(note, quote=False)}</span>'
        "</div>"
    )


def demo_banner_html() -> str:
    """The banner above every page in `money demo`."""
    return mode_banner_html("demo")


def flash_value(messages: str | list[tuple[str, Kind]], seconds: float = 4.0) -> tuple[list[tuple[str, Kind]], float]:
    if isinstance(messages, str):
        messages = [(messages, "note")]
    return (list(messages), time.monotonic() + seconds)


def set_flash(key: str, messages: str | list[tuple[str, Kind]], seconds: float = 4.0) -> None:
    """Notes to show after st.rerun(). They last a few seconds, not one run: a widget such as
    st.data_editor can trigger an extra rerun right after, which would wipe a one-run note."""
    st.session_state[key] = flash_value(messages, seconds)


def has_flash(key: str) -> bool:
    """Whether show_flash(key) has notes to show on this run."""
    item = st.session_state.get(key)
    return bool(item) and time.monotonic() <= item[1]


def show_flash(key: str) -> None:
    item = st.session_state.get(key)
    if not item:
        return
    messages, until = item
    if time.monotonic() > until:
        del st.session_state[key]
        return
    for text, kind in messages:
        callout(text, kind)


def _luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    channels = [int(h[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: str, bg: str) -> float:
    """WCAG 2.1 contrast ratio, 1.0 to 21.0."""
    a, b = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)
