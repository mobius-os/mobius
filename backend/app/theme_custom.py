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

# Accents offered in Settings: the accents of themes Möbius already has, and a
# neutral gray for an interface without colour.
ACCENTS = {
  "#8b6cf7": "Möbius",
  "#0091ff": "Blue",
  "#22d3ee": "Cyan",
  "#46a758": "Green",
  "#cba6f7": "Lavender",
  "#ebbcba": "Rose",
  "#8e8e93": "Gray",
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
# edges that read as lines. Written after a background, over its values, and
# worked out for the surfaces it lands on (see _high_contrast). Each share is
# how much of the letters' colour a token starts with, over the page.
CONTRAST = ("default", "high")
_HIGH_MUTED, _HIGH_BORDER, _HIGH_BORDER_LIGHT = 0.84, 0.46, 0.34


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
_SURFACES = ("--bg", "--surface", "--surface-2")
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


_ALIAS_RE = re.compile(r"var\(\s*(--[\w-]+)\s*(?:,(.*))?\)", re.S)


def _resolved(values: dict[str, str]) -> dict[str, str]:
  """`values` with each plain alias (`var(--x)`, `var(--x, fallback)`) followed
  to the value it stands for. An alias that leads nowhere, or round in a
  circle, stays as written and so never parses as a colour."""
  out = {}
  for name, value in values.items():
    seen = {name}
    while m := _ALIAS_RE.fullmatch(value):
      target = m.group(1)
      if target in seen:
        break
      seen.add(target)
      if target in values:
        value = values[target].strip()
      elif m.group(2):
        value = m.group(2).strip()
      else:
        break
    out[name] = value
  return out


def _unsettled(owner_css: str) -> set[str]:
  """The custom properties the theme also sets where their value on the page
  cannot be known here: under a condition or layer, or on another selector."""
  from app import theme

  nodes, exact = theme._parse_css(theme._GENERATED_BLOCK_RE.sub(" ", owner_css or ""))
  if not exact:
    return {*_BG_KEYS, *_TEXT_ROLES, "--accent", "--danger", "--green", "--warning"}
  return theme._custom_names([
    node for node in nodes if node.body is None or not all(
      _ROOT_PART_RE.fullmatch(part.strip(theme._CSS_WS)) for part in node.head.split(","))
  ])


def _painted(owner_css: str, mode: str, laid: dict[str, str]) -> tuple[dict[str, str], set[str]]:
  """(what each token resolves to on the page once `laid` goes over the theme,
  the tokens that cannot be told). A token the theme leaves out has the
  default the server fills in for it, which follows the theme's own page
  colour and not the saved mode: a white theme can be labelled dark."""
  from app import theme

  own, declared_anywhere = _root_values(owner_css, mode)
  defaults = (theme.theme_defaults_for_css(owner_css) if (owner_css or "").strip()
              else theme._shipped_palette(mode))
  values = {name: value for name, value in defaults.items() if name not in declared_anywhere}
  values.update(own)
  values.update(laid)
  return _resolved(values), _unsettled(owner_css) - set(laid)


_CHANNELS_RE = re.compile(r"rgba?\(([^)]*)\)")


def _over(value: str, backdrop: tuple[int, int, int]) -> tuple[int, int, int] | None:
  """The opaque colour `value` paints on `backdrop`; a see-through hex or
  rgb() is composited. None for a colour this module cannot read."""
  from app import theme

  text = (value or "").strip().lower()
  if m := re.fullmatch(r"#([0-9a-f]{4}|[0-9a-f]{8})", text):
    digits = m.group(1) if len(m.group(1)) == 8 else "".join(c * 2 for c in m.group(1))
    solid, alpha = f"#{digits[:6]}", int(digits[6:], 16) / 255
  elif (m := _CHANNELS_RE.fullmatch(text)) and len(parts := re.split(r"[\s,/]+", m.group(1).strip())) == 4:
    if not theme._CSS_NUMBER_RE.fullmatch(parts[3]):
      return None
    solid = f"rgb({' '.join(parts[:3])})"
    alpha = float(parts[3][:-1]) / 100 if parts[3].endswith("%") else float(parts[3])
  else:
    solid, alpha = text, 1.0
  rgb = theme._parse_css_rgb(solid)
  return theme._mix_toward(backdrop, rgb, max(0.0, min(1.0, alpha))) if rgb else None


def _surfaces_of(painted: dict[str, str], unsettled: set[str]) -> list[tuple[int, int, int]] | None:
  """The page, card and raised panel as painted, or None when one of them
  cannot be told, so nothing can be promised about a colour on it."""
  from app import theme

  page = theme._parse_css_rgb(painted.get("--bg", ""))
  if page is None or unsettled & set(_SURFACES):
    return None
  surfaces = [page, *(_over(painted.get(name, ""), page) for name in _SURFACES[1:])]
  return surfaces if all(surfaces) else None


def _switch_track(accent: str, surfaces: list[tuple[int, int, int]]) -> str | None:
  """The "on" track for a white switch knob: the accent, deepened (or
  lightened) just enough that the knob reads on it (3:1) and the track still
  stands out from every one of `surfaces`, the page and the card a switch
  sits on (3:1). None when no mix does all of it; the switch then keeps the
  accent's own label colour for its knob."""
  from app import theme

  rgb = theme._parse_css_rgb(accent)
  if not rgb:
    return None

  def meets(c):
    return all(theme._rgb_contrast(c, other) >= 3 for other in (theme._WHITE, *surfaces))

  return theme._nearest_passing_mix(rgb, theme._BLACK, meets)


def _high_contrast(painted: dict[str, str], unsettled: set[str]) -> dict[str, str]:
  """The letters, helper text and edges of high contrast, for the surfaces
  they are painted on. A token is written only when it is known to read at
  least as well as the one it replaces on every surface; where that cannot be
  told, the theme keeps its own."""
  from app import theme

  surfaces = _surfaces_of(painted, unsettled)
  if surfaces is None:
    return {}
  page = surfaces[0]

  def reads(name_or_rgb) -> list[float] | None:
    """The contrast on each surface, or None when the colour is not known."""
    if isinstance(name_or_rgb, str):
      if name_or_rgb in unsettled:
        return None
      colours = [_over(painted.get(name_or_rgb, ""), s) for s in surfaces]
      if not all(colours):
        return None
    else:
      colours = [name_or_rgb] * len(surfaces)
    return [theme._rgb_contrast(c, s) for c, s in zip(colours, surfaces)]

  out = {}
  text = max((theme._WHITE, theme._BLACK), key=lambda c: min(reads(c)))
  own = reads("--text")
  if min(reads(text)) < theme._MIN_TEXT_CONTRAST or (own and min(own) >= min(reads(text))):
    # Light and dark surfaces in one theme, or letters already at full strength.
    text = _over(painted.get("--text", ""), page) if own else None
    if text is None:
      return {}
  else:
    out["--text"] = theme._to_hex(text)

  for name, share, least in (
    ("--muted", _HIGH_MUTED, theme._MIN_TEXT_CONTRAST),
    ("--border", _HIGH_BORDER, 3),
    ("--border-light", _HIGH_BORDER_LIGHT, 0),
  ):
    own = reads(name)
    if own is None:
      continue
    for percent in range(round(share * 100), 101):
      mixed = theme._mix_toward(page, text, percent / 100)
      if all(new >= max(least, old) for new, old in zip(reads(mixed), own)):
        out[name] = theme._to_hex(mixed)
        break
  return out


def theme_accent(owner_css: str, mode: str) -> str | None:
  """The accent the theme shows when no accent is chosen, as hex, or None when
  the theme writes it in a form or place this cannot read."""
  from app import theme

  own = _root_values(owner_css, mode)[0].get("--accent")
  if own is None:
    written = theme._GENERATED_BLOCK_RE.sub(" ", owner_css)
    return None if re.search(r"--accent\s*:", written) else next(iter(ACCENTS))
  rgb = theme._parse_css_rgb(own)
  return theme._to_hex(rgb) if rgb else None


def css_for(values: dict, owner_css: str, mode: str) -> str:
  """The rule laid over `owner_css` (the theme as saved, in `mode`)."""
  from app import theme  # theme imports this module

  lines = []
  accent = values.get("accent")
  laid = background_vars(values.get("background"), mode)
  high = values.get("contrast") == "high"
  if accent or laid or high:
    painted, unsettled = _painted(owner_css, mode, laid)
    surfaces = _surfaces_of(painted, unsettled)
  if laid:
    lines += [f"{name}: {value}" for name, value in laid.items()]
  if accent:
    own, declared_anywhere = _root_values(owner_css, mode)
    # The label the theme's own status fills are painted with, before the
    # owner's accent changes --accent-fg: the theme's effective --accent-fg,
    # else the default worked out for it. A theme that names its own status
    # label keeps it (nothing is written). Written as hex only: the owner's
    # own text never enters this rule.
    own_fg = theme._parse_css_rgb(_resolved(own).get("--accent-fg", ""))
    status_fg = theme._to_hex(own_fg) if own_fg else theme.theme_role_vars(own, mode)["--accent-fg"]
    declared = {k: v for k, v in painted.items() if not k.startswith("--accent")}
    declared["--accent"] = accent
    roles = theme.theme_role_vars(declared, mode, unsettled - {"--accent"})
    lines += [
      f"--accent: {accent}",
      f"--accent-hover: color-mix(in srgb, {accent} 86%, #000)",
      f"--accent-dim: color-mix(in srgb, {accent} 14%, transparent)",
    ]
    lines += [f"{name}: {roles[name]}" for name in _ACCENT_ROLES if name in roles]
    # Surfaces that cannot be told get the track for the mode's own page.
    switch_on = _switch_track(accent, surfaces[:2] if surfaces else [
      theme._WHITE if mode == "light" else theme._BLACK])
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
  elif laid:
    # The theme's own accent and status colours, with their text roles worked
    # out again for the new page so links and labels stay readable on it.
    roles = theme.theme_role_vars(painted, mode, unsettled)
    # The theme's own switch can sink into a new page or card; it then gets
    # the same track a picked accent would.
    fill = theme._parse_css_rgb(painted.get("--accent-fill", ""))
    if surfaces and fill and "--m-switch-on" not in painted and any(
        theme._rgb_contrast(fill, s) < 3 for s in surfaces[:2]):
      switch_on = _switch_track(painted.get("--accent", ""), surfaces[:2])
      if switch_on:
        lines += [f"--m-switch-on: {switch_on}", "--m-switch-thumb: #ffffff"]
  if laid:
    written = {line.split(":", 1)[0] for line in lines}
    # A role is replaced only by a colour worked out to read here. When the
    # base cannot be read the answer is a bare var(<base>), which promises
    # nothing, so the theme's own role stays.
    lines += [f"{name}: {roles[name]}" for name in _TEXT_ROLES
              if name not in written and theme._parse_css_rgb(roles.get(name, ""))]
  if high:
    lines += [f"{name}: {value}" for name, value in _high_contrast(painted, unsettled).items()]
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
