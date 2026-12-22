"""Customization: a few owner choices laid over whatever theme Möbius wears.

Settings → Customization saves them to `shared/customization.json`. The served
theme gets one rule from them, after the owner's CSS: the accent with every
accent role worked out for the theme's own surfaces and mode (so a light
accent still gets a readable fill and label), the corner tokens of menus,
dialogs and two-choice tracks, a background from one of the Looks in the
Design System app, high contrast, the chat text and width scales, and the
sidebar and density choices the shell reads. theme.css itself is never rewritten, so the theme,
the light/dark switch and "Reset to default" each leave the others alone.
"""

import json
import re
from pathlib import Path

from app.storage_io import atomic_write

# Accents offered in Settings: each is the accent of a theme Möbius already has.
ACCENTS = {
  "#8b6cf7": "Möbius",
  "#0091ff": "Blue",
  "#22d3ee": "Cyan",
  "#46a758": "Green",
  "#cba6f7": "Lavender",
  "#ebbcba": "Rose",
}

# Corner steps for the token surfaces (menus, dialogs, phone sheets, tracks).
# "default" writes nothing, so each surface keeps today's corner.
CORNERS = {
  "sharp": {
    "--m-radius-menu": "6px", "--m-radius-menu-row": "4px",
    "--m-radius-dialog": "8px", "--m-radius-sheet": "8px",
    "--m-radius-seg": "6px", "--m-radius-seg-thumb": "4px",
  },
  "default": {},
  "round": {
    "--m-radius-menu": "16px", "--m-radius-menu-row": "10px",
    "--m-radius-dialog": "22px", "--m-radius-sheet": "22px",
    "--m-radius-seg": "999px", "--m-radius-seg-thumb": "999px",
  },
}

# Backgrounds: the page, panels, edges and letters of a Look from the Design
# System app, for dark and light. Each Look pairs its letters with its own
# page (checked there for contrast), so the text colours come along; the
# accent stays the theme's or the one picked above. Clear's light helper grey
# is one step darker than the Look's (#6b6b70), to keep 4.5:1 on its raised panel. Keys are the base tokens
# a light/dark switch already rewrites (theme._STRUCTURAL_KEYS).
_BG_KEYS = ("--bg", "--surface", "--surface-2", "--border", "--border-light", "--text", "--muted")
BACKGROUNDS = {
  "clear": ("Clear", ("#000000", "#1c1c1e", "#2c2c2e", "#38383a", "#2c2c2e", "#ffffff", "#98989d"),
            ("#ffffff", "#f2f2f7", "#e5e5ea", "#c6c6c8", "#e5e5ea", "#000000", "#66666b")),
  "technical": ("Technical", ("#0b0c0e", "#141619", "#1d2024", "#2a2e34", "#1d2024", "#eceef1", "#8b929c"),
                ("#ffffff", "#f3f5f7", "#e6e9ed", "#d0d5dc", "#e6e9ed", "#14171c", "#5b6370")),
  "soft": ("Soft", ("#141218", "#211f26", "#36343b", "#49454f", "#36343b", "#e6e0e9", "#cac4d0"),
           ("#fef7ff", "#f3edf7", "#e6e0e9", "#cac4d0", "#e6e0e9", "#1d1b20", "#49454f")),
  "warm": ("Warm", ("#12100e", "#221e1a", "#2e2924", "#3e3731", "#2e2924", "#f5f0ea", "#a59d94"),
           ("#fdfbf8", "#f5f0e9", "#eae3d9", "#d8cec1", "#eae3d9", "#221e1a", "#6a6157")),
  "night": ("Night blue", ("#05070d", "#0b1220", "#111b2e", "#1e2c45", "#142036", "#e6f1ff", "#8aa0bf"),
            ("#f8fbff", "#ecf3fb", "#dde8f5", "#c2d1e4", "#dde8f5", "#0b1220", "#4d5f78")),
  "pastel": ("Pastel", ("#1e1e2e", "#262637", "#313244", "#787c91", "#45475a", "#cdd6f4", "#a6adc8"),
             ("#eff1f5", "#e6e9ef", "#dce0e8", "#7c7f8e", "#ccd0da", "#4c4f69", "#5c5f77")),
  "petal": ("Petal", ("#191724", "#1f1d2e", "#26233a", "#726e8a", "#403d52", "#e0def4", "#a6a2c2"),
            ("#faf4ed", "#fffaf3", "#f2e9e1", "#878396", "#dfdad9", "#575279", "#68647f")),
  "ink": ("Ink", ("#100f0f", "#1c1b1a", "#282726", "#73726e", "#343331", "#cecdc3", "#9f9d96"),
          ("#fffcf0", "#f2f0e5", "#e6e4d9", "#83817c", "#dad8ce", "#100f0f", "#666560")),
  "forest": ("Forest", ("#2d353b", "#343f44", "#3d484d", "#89958d", "#475258", "#d3c6aa", "#b0b7af"),
             ("#fdf6e3", "#f4f0d9", "#efebd4", "#7f887e", "#e6e2cc", "#4f5b62", "#5f6b64")),
  "woodblock": ("Woodblock", ("#1f1f28", "#2a2a37", "#363646", "#82817a", "#363646", "#dcd7ba", "#a9a58f"),
                ("#f2ecbc", "#e5ddb0", "#e7dba0", "#7e7a6c", "#d5cea3", "#43436c", "#545464")),
  "sage": ("Sage", ("#111210", "#181917", "#212220", "#6b706a", "#383a36", "#eceeec", "#afb5ad"),
           ("#fcfdfc", "#f8faf8", "#eff1ef", "#828a81", "#d7dad7", "#1d211c", "#60655f")),
}

# High contrast: letters at full strength, helper text close to them and
# edges that read as lines. Written after a background, over its values.
CONTRAST = ("default", "high")
_HIGH_TEXT = {"dark": "#ffffff", "light": "#000000"}


def background_vars(key: str | None, mode: str) -> dict[str, str]:
  """The base tokens of background `key` in `mode`, or {}."""
  entry = BACKGROUNDS.get(key or "")
  if not entry:
    return {}
  return dict(zip(_BG_KEYS, entry[2] if mode == "light" else entry[1]))


# Layout choices: the first of each is the default and is never written.
# Text and width scale lengths the stylesheet already has (so the desktop
# density copy still applies); sidebar and density are read by the shell.
SIDEBAR = ("shown", "icons", "hidden", "auto")
TEXT = ("default", "large")
DENSITY = ("comfortable", "compact")
WIDTH = ("normal", "wide")
TEXT_SCALE = {"large": "1.15"}
WIDTH_SCALE = {"wide": "1.3"}
_CHOICE_KEYS = {
  "sidebar": (SIDEBAR, "Pick shown, icons, hidden or auto for the sidebar."),
  "text": (TEXT, "Pick default or large text."),
  "density": (DENSITY, "Pick comfortable or compact."),
  "chat_width": (WIDTH, "Pick normal or wide for the chat."),
  "contrast": (CONTRAST, "Pick default or high contrast."),
}

_HEX_RE = re.compile(r"#[0-9a-f]{6}")
_ACCENT_ROLES = ("--accent-text", "--accent-fill", "--accent-fill-hover", "--accent-fg")
# The text roles read on the page itself, worked out again for a new background.
_TEXT_ROLES = ("--accent-text", "--danger-text", "--green-text", "--warning-text")
# Status fills keep the label the theme paired them with: a light accent turns
# --accent-fg dark, which must not reach a danger or green button.
_STATUS_FG = ("--danger-fg", "--green-fg")
# Specificity above a theme's own strengthened `:root:root:root:root` variable blocks.
_SELECTOR = ":root:root:root:root:root"
FILE_NAME = "customization.json"


class InvalidCustomization(ValueError):
  """A value Settings does not offer; the message is for the owner."""


def path(data_dir: str) -> Path:
  return Path(data_dir) / "shared" / FILE_NAME


def clean(values: dict | None) -> dict:
  """Only the known keys, each checked; a missing or default value is left out.

  Also the boundary for the saved file, which may hold anything: a value that
  is not one of the offered strings raises InvalidCustomization, never a
  TypeError, so `read` can fall back.
  """
  values = values or {}
  if not isinstance(values, dict):
    raise InvalidCustomization("Customization must be a set of choices.")
  for key in ("accent", "corners", "background", *_CHOICE_KEYS):
    if values.get(key) is not None and not isinstance(values[key], str):
      raise InvalidCustomization("Pick one of the offered choices.")
  out = {}
  accent = values.get("accent")
  if accent not in (None, ""):
    accent = accent.strip().lower()
    if not _HEX_RE.fullmatch(accent):
      raise InvalidCustomization("Pick one of the accent colours.")
    out["accent"] = accent
  corners = values.get("corners")
  if corners not in (None, "", "default"):
    if corners not in CORNERS:
      raise InvalidCustomization("Pick sharp, default or round corners.")
    out["corners"] = corners
  background = values.get("background")
  if background not in (None, "", "theme"):
    if background not in BACKGROUNDS:
      raise InvalidCustomization("Pick one of the backgrounds.")
    out["background"] = background
  for key, (allowed, message) in _CHOICE_KEYS.items():
    value = values.get(key)
    if value in (None, "", allowed[0]):
      continue
    if value not in allowed:
      raise InvalidCustomization(message)
    out[key] = value
  return out


def read(data_dir: str) -> dict:
  """The saved choices, or {} when there are none or the file is unusable.

  InvalidCustomization and JSONDecodeError are both ValueErrors, so a damaged
  file never stops the theme or the web manifest from being served.
  """
  try:
    return clean(json.loads(path(data_dir).read_text(encoding="utf-8")))
  except (OSError, ValueError):
    return {}


def save(data_dir: str, values: dict) -> dict:
  """Saves the choices; saving none removes the file."""
  values = clean(values)
  if not values:
    clear(data_dir)
    return values
  path(data_dir).parent.mkdir(parents=True, exist_ok=True)
  atomic_write(path(data_dir), json.dumps(values, sort_keys=True))
  return values


def clear(data_dir: str) -> bool:
  try:
    path(data_dir).unlink()
    return True
  except FileNotFoundError:
    return False


_ROOT_PART_RE = re.compile(
  r"((?::root)+)(?:\[data-theme=(?P<q>['\"]?)(?P<mode>dark|light)(?P=q)\])?((?::root)*)"
)


def _root_values(owner_css: str, mode: str) -> tuple[dict[str, str], set[str]]:
  """(what each custom property resolves to at the root, every custom
  property the theme declares anywhere).

  Unlike the plain-:root scan, a stronger root selector the theme uses for
  its variables (`:root:root`, `:root[data-theme="light"]`) counts with its
  real weight: !important first, then specificity, then the later rule.
  Conditions, layers and other selectors are left out; their names are in
  the second set, so a caller can tell "declared somewhere" from "absent".
  """
  from app import theme

  nodes, exact = theme._parse_css(theme._GENERATED_BLOCK_RE.sub(" ", owner_css or ""))
  if not exact:
    return {}, set()
  ranked: dict[str, tuple[tuple[bool, int, int], str]] = {}
  order = 0
  for node in nodes:
    if node.body is None:
      continue
    for part in node.head.split(","):
      m = _ROOT_PART_RE.fullmatch(part.strip(theme._CSS_WS))
      if not m or m.group("mode") not in (None, mode):
        continue
      weight = part.count(":root") + (1 if m.group("mode") else 0)
      for name, value, _node in theme._custom_declarations(node.body):
        order += 1
        key = (bool(theme._IMPORTANT_RE.search(value)), weight, order)
        if name not in ranked or key > ranked[name][0]:
          ranked[name] = (key, theme._IMPORTANT_RE.sub("", value).strip(theme._CSS_WS))
  return {name: value for name, (_key, value) in ranked.items()}, theme._custom_names(nodes)


def _switch_track(accent: str, page: str, mode: str) -> str | None:
  """The "on" track for a white switch knob: the accent, deepened (or
  lightened) just enough that the knob reads on it (3:1) and the track still
  stands out from the page (3:1). None when no mix does both; the switch then
  keeps the accent's own label colour for its knob."""
  from app import theme

  rgb = theme._parse_css_rgb(accent)
  page_rgb = theme._parse_css_rgb(page) or (theme._WHITE if mode == "light" else theme._BLACK)
  if not rgb:
    return None

  def meets(c):
    return theme._rgb_contrast(c, theme._WHITE) >= 3 and theme._rgb_contrast(c, page_rgb) >= 3

  return theme._nearest_passing_mix(rgb, theme._BLACK, meets)


def css_for(values: dict, owner_css: str, mode: str) -> str:
  """The rule laid over `owner_css` (the theme as saved, in `mode`)."""
  from app import theme  # theme imports this module

  lines = []
  accent = values.get("accent")
  surfaces = background_vars(values.get("background"), mode)
  if surfaces:
    lines += [f"{name}: {value}" for name, value in surfaces.items()]
  if accent:
    own, declared_anywhere = _root_values(owner_css, mode)
    declared = {k: v for k, v in own.items() if not k.startswith("--accent")}
    declared.update(surfaces)
    # The label the theme's own status fills are painted with, before the
    # owner's accent changes --accent-fg: the theme's effective --accent-fg,
    # else the default worked out for it. A theme that names its own status
    # label keeps it (nothing is written). Written as hex only: the owner's
    # own text never enters this rule.
    own_fg = theme._parse_css_rgb(own.get("--accent-fg", ""))
    status_fg = theme._to_hex(own_fg) if own_fg else theme.theme_role_vars(own, mode)["--accent-fg"]
    declared["--accent"] = accent
    roles = theme.theme_role_vars(declared, mode)
    lines += [
      f"--accent: {accent}",
      f"--accent-hover: color-mix(in srgb, {accent} 86%, #000)",
      f"--accent-dim: color-mix(in srgb, {accent} 14%, transparent)",
    ]
    lines += [f"{name}: {roles[name]}" for name in _ACCENT_ROLES if name in roles]
    switch_on = _switch_track(accent, declared.get("--bg", ""), mode)
    if switch_on:
      lines += [f"--m-switch-on: {switch_on}", "--m-switch-thumb: #ffffff"]
    # The status label's own role, apart from the accent: every status
    # button falls back to it (var(--danger-fg, var(--status-fg, …))), so a
    # theme label that does not apply in this mode (declared only for the
    # other mode, under a condition or a layer) never leaves the fill with
    # the new accent's label.
    lines.append(f"--status-fg: {status_fg}")
    # Where no theme label can be in play, or the theme's label is its
    # --accent-fg, the label is written outright too.
    lines += [f"{name}: {status_fg}" for name in _STATUS_FG
              if name not in declared_anywhere or "--accent-fg" in own.get(name, "")]
  elif surfaces:
    # The theme's own accent and status colours, with their text roles worked
    # out again for the new page so links and labels stay readable on it.
    own, _declared_anywhere = _root_values(owner_css, mode)
    declared = {**own, **surfaces}
    roles = theme.theme_role_vars(declared, mode)
  if surfaces:
    written = {line.split(":", 1)[0] for line in lines}
    lines += [f"{name}: {roles[name]}" for name in _TEXT_ROLES if name in roles and name not in written]
  if values.get("contrast") == "high":
    lines += [
      f"--text: {_HIGH_TEXT.get(mode, _HIGH_TEXT['dark'])}",
      "--muted: color-mix(in srgb, var(--text) 84%, var(--bg))",
      "--border: color-mix(in srgb, var(--text) 46%, var(--bg))",
      "--border-light: color-mix(in srgb, var(--text) 34%, var(--bg))",
    ]
  lines += [f"{name}: {value}" for name, value in CORNERS.get(values.get("corners"), {}).items()]
  if values.get("text") in TEXT_SCALE:
    lines.append(f"--m-chat-text-scale: {TEXT_SCALE[values['text']]}")
  if values.get("chat_width") in WIDTH_SCALE:
    lines.append(f"--m-chat-width-scale: {WIDTH_SCALE[values['chat_width']]}")
  # Read by the shell (lib/customizationPrefs.js), not by any style rule.
  for key in ("sidebar", "density"):
    if values.get(key):
      lines.append(f"--m-pref-{key}: {values[key]}")
  if not lines:
    return ""
  body = "\n".join(f"  {line};" for line in lines)
  return f"\n/* Möbius customization (Settings) */\n{_SELECTOR} {{\n{body}\n}}\n"


def choices() -> dict:
  """What Settings offers, so the page and the server agree."""
  return {
    "accents": [{"value": value, "label": label} for value, label in ACCENTS.items()],
    "corners": list(CORNERS),
    "backgrounds": [
      {"value": key, "label": label, "dark": dark[0], "dark_panel": dark[1], "light": light[0], "light_panel": light[1]}
      for key, (label, dark, light) in BACKGROUNDS.items()
    ],
    "contrast": list(CONTRAST),
    "sidebar": list(SIDEBAR),
    "text": list(TEXT),
    "density": list(DENSITY),
    "chat_width": list(WIDTH),
  }
