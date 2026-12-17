"""Customization: a few owner choices laid over whatever theme Möbius wears.

Settings → Customization saves them to `shared/customization.json`. The served
theme gets one rule from them, after the owner's CSS: the accent with every
accent role worked out for the theme's own surfaces and mode (so a light
accent still gets a readable fill and label), the corner tokens of menus,
dialogs and two-choice tracks, the chat text and width scales, and the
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
}

_HEX_RE = re.compile(r"#[0-9a-f]{6}")
_ACCENT_ROLES = ("--accent-text", "--accent-fill", "--accent-fill-hover", "--accent-fg")
# Specificity above a theme's own strengthened `:root:root:root:root` variable blocks.
_SELECTOR = ":root:root:root:root:root"
FILE_NAME = "customization.json"


class InvalidCustomization(ValueError):
  """A value Settings does not offer; the message is for the owner."""


def path(data_dir: str) -> Path:
  return Path(data_dir) / "shared" / FILE_NAME


def clean(values: dict | None) -> dict:
  """Only the known keys, each checked; a missing or default value is left out."""
  values = values or {}
  out = {}
  accent = values.get("accent")
  if accent not in (None, ""):
    accent = str(accent).strip().lower()
    if not _HEX_RE.fullmatch(accent):
      raise InvalidCustomization("Pick one of the accent colours.")
    out["accent"] = accent
  corners = values.get("corners")
  if corners not in (None, "", "default"):
    if corners not in CORNERS:
      raise InvalidCustomization("Pick sharp, default or round corners.")
    out["corners"] = corners
  for key, (allowed, message) in _CHOICE_KEYS.items():
    value = values.get(key)
    if value in (None, "", allowed[0]):
      continue
    if value not in allowed:
      raise InvalidCustomization(message)
    out[key] = value
  return out


def read(data_dir: str) -> dict:
  """The saved choices, or {} when there are none or the file is unusable."""
  try:
    return clean(json.loads(path(data_dir).read_text(encoding="utf-8")))
  except (OSError, ValueError, AttributeError):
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


def css_for(values: dict, owner_css: str, mode: str) -> str:
  """The rule laid over `owner_css` (the theme as saved, in `mode`)."""
  from app import theme  # theme imports this module

  lines = []
  accent = values.get("accent")
  if accent:
    scanned = theme._scan_theme_css(owner_css)
    declared = {k: v for k, v in (scanned[0] if scanned else {}).items()
                if not k.startswith("--accent")}
    declared["--accent"] = accent
    roles = theme.theme_role_vars(declared, mode)
    lines += [
      f"--accent: {accent}",
      f"--accent-hover: color-mix(in srgb, {accent} 86%, #000)",
      f"--accent-dim: color-mix(in srgb, {accent} 14%, transparent)",
    ]
    lines += [f"{name}: {roles[name]}" for name in _ACCENT_ROLES if name in roles]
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
    "sidebar": list(SIDEBAR),
    "text": list(TEXT),
    "density": list(DENSITY),
    "chat_width": list(WIDTH),
  }
