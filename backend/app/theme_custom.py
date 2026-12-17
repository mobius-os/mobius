"""Customization: a few owner choices laid over whatever theme Möbius wears.

Settings → Customization saves them to `shared/customization.json`. The served
theme gets one rule from them, after the owner's CSS: the accent with every
accent role worked out for the theme's own surfaces and mode (so a light
accent still gets a readable fill and label), and the corner tokens of menus,
dialogs and two-choice tracks. theme.css itself is never rewritten, so the theme,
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
  if not lines:
    return ""
  body = "\n".join(f"  {line};" for line in lines)
  return f"\n/* Möbius customization (Settings) */\n{_SELECTOR} {{\n{body}\n}}\n"


def choices() -> dict:
  """What Settings offers, so the page and the server agree."""
  return {
    "accents": [{"value": value, "label": label} for value, label in ACCENTS.items()],
    "corners": list(CORNERS),
  }
