"""Theme colour roles: text-safe and fill-safe tokens, their augmentation, and
parity between the two places that spell the shipped palette.

The shipped palette is written twice on purpose (the server default and the
app frame's no-signal fallbacks, which must paint before the server can be
consulted). These tests keep the two copies identical, so a palette edit
fails here instead of flashing a stale colour in an app.
"""

import json
import re
from pathlib import Path

import pytest

from app import theme
from app.theme import DEFAULT_THEME, _LIGHT_DEFAULTS, _ensure_core_vars

REPO = Path(__file__).resolve().parents[2]
APP_FRAME = REPO / "frontend" / "public" / "app-frame.html"
ROLE_CASES = Path(__file__).with_name("theme_role_cases.json")
CSS_CASES = REPO / "frontend" / "src" / "lib" / "__tests__" / "themeCssCases.json"

SURFACES = ("--bg", "--surface", "--surface-2")
TEXT_ROLES = ("--accent-text", "--danger-text", "--green-text", "--warning", "--warning-text")
FILL_ROLES = ("--accent-fill", "--accent-fill-hover", "--danger-fill", "--green-fill")


def _vars(block: str) -> dict[str, str]:
  return {m.group(1): m.group(2).strip() for m in re.finditer(r"(--[\w-]+)\s*:\s*([^;]+);", block)}


def _frame_blocks() -> tuple[dict[str, str], dict[str, str]]:
  html = APP_FRAME.read_text(encoding="utf-8")
  dark = re.search(r"\n\s*:where\(:root\) \{(.*?)\n\s*\}", html, re.S)
  light = re.search(r':where\(:root\[data-theme="light"\]\) \{(.*?)\}', html, re.S)
  assert dark and light
  # The --m- shape, space and type tokens beside the palette mirror
  # src/index.css, and scripts/check-app-frame-tokens.mjs compares those.
  frame_dark = {
    k: v for k, v in _vars(dark.group(1)).items()
    if not k.startswith(("--mobius-", "--m-"))
  }
  return frame_dark, _vars(light.group(1))


def _shipped(mode: str) -> dict[str, str]:
  palette = _vars(DEFAULT_THEME)
  if mode == "light":
    palette.update(_LIGHT_DEFAULTS)
  return palette


def _contrast(a: str, b: str) -> float:
  la = theme._relative_luminance(theme._parse_css_rgb(a))
  lb = theme._relative_luminance(theme._parse_css_rgb(b))
  hi, lo = max(la, lb), min(la, lb)
  return (hi + 0.05) / (lo + 0.05)


# --- palette parity --------------------------------------------------------


def test_app_frame_fallbacks_match_the_server_palette():
  frame_dark, frame_light = _frame_blocks()
  assert frame_dark == _vars(DEFAULT_THEME)
  assert {**frame_dark, **frame_light} == _shipped("light")


# --- shipped contrast --------------------------------------------------------


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_shipped_text_roles_read_on_every_surface(mode):
  palette = _shipped(mode)
  for role in TEXT_ROLES:
    for surface in SURFACES:
      ratio = _contrast(palette[role], palette[surface])
      assert ratio >= 4.5, f"{mode} {role} on {surface}: {ratio:.2f}"


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_shipped_fills_carry_the_accent_foreground_for_small_text(mode):
  palette = _shipped(mode)
  for role in FILL_ROLES:
    ratio = _contrast(palette["--accent-fg"], palette[role])
    assert ratio >= 4.5, f"{mode} --accent-fg on {role}: {ratio:.2f}"


def test_brand_accent_is_unchanged():
  assert _shipped("dark")["--accent"] == "#8b6cf7"
  assert _shipped("light")["--accent"] == "#8b6cf7"


# --- the generated defaults block and the cascade ----------------------------
#
# Contract: the served theme is the owner's CSS preceded by one generated
# `:where(:root)` block of every core variable. `_resolve_root` applies the
# effective CSS's root-targeting rules in cascade order (importance, then
# specificity, then source order), which is what proves that owner
# declarations always win and every core variable still resolves -- rather
# than trusting either implementation's own reading of the CSS.

_ROOT_SPECIFICITY = {":where(:root)": 0, "html": 1, ":root": 10}


def _resolve_root(css: str, conditions_match: bool = False) -> dict[str, str]:
  """Root custom properties after the cascade, for the rule shapes the
  fixtures use: cascade layers (named, anonymous, nested, order statements
  and `@import ... layer(x)`), @media/@supports (all matching or none),
  `:where(:root)`, `html` and `:root`.  Precedence for normal declarations:
  unlayered beats any layer, a later-declared layer beats an earlier one,
  then specificity, then source order; !important beats normal."""
  text, mask, ok = theme._lex_theme_css(css)
  assert ok, "fixture must be lexable for the cascade oracle"
  layer_order: list[str] = []
  decls: list[tuple] = []
  anonymous = iter(range(10_000))

  def declare(name: str) -> None:
    if name not in layer_order:
      layer_order.append(name)

  def walk(start: int, end: int, layer: str | None) -> None:
    i = segment = start
    while i < end:
      if mask[i] == ";":
        statement = " ".join(text[segment:i].split())
        m = re.fullmatch(r"@layer (.+)", statement)
        if m:
          for name in m.group(1).split(","):
            declare(f"{layer}.{name.strip()}" if layer else name.strip())
        m = re.search(r"\blayer\(([^)]+)\)", statement) if statement.startswith("@import") else None
        if m:
          declare(m.group(1).strip())
        segment = i + 1
      elif mask[i] == "{":
        depth, j = 1, i + 1
        while depth:
          depth += {"{": 1, "}": -1}.get(mask[j], 0)
          j += 1
        prelude = " ".join(text[segment:i].split())
        body = (i + 1, j - 1)
        if prelude.startswith("@layer"):
          name = prelude[len("@layer"):].strip() or f"<anonymous {next(anonymous)}>"
          qualified = f"{layer}.{name}" if layer else name
          declare(qualified)
          walk(*body, qualified)
        elif prelude.startswith(("@media", "@supports")):
          if conditions_match:
            walk(*body, layer)
        elif prelude in _ROOT_SPECIFICITY:
          cuts = [i] + [k for k in range(i + 1, j - 1) if mask[k] == ";"] + [j - 1]
          for a, b in zip(cuts, cuts[1:]):
            m = re.fullmatch(r"\s*(--[\w-]+)\s*:(.*)", text[a + 1:b], re.S)
            if m:
              value = m.group(2).strip()
              important = value.lower().endswith("!important")
              if important:
                value = value[:-len("!important")].strip()
              decls.append((important, layer, _ROOT_SPECIFICITY[prelude], len(decls), m.group(1), value))
        i = segment = j
        continue
      i += 1

  walk(0, len(text), None)

  def rank(decl):
    important, layer, specificity, order, _name, _value = decl
    layer_rank = len(layer_order) if layer is None else layer_order.index(layer)
    return (important, layer_rank if not important else -layer_rank, specificity, order)

  resolved: dict[str, str] = {}
  for decl in sorted(decls, key=rank):
    resolved[decl[4]] = decl[5]
  return resolved


CORE_VARS = set(_shipped("dark"))


def _css_cases() -> list[dict]:
  return json.loads(CSS_CASES.read_text(encoding="utf-8"))


def test_stylesheet_cases():
  """The shell's applier tests paint these `expected` values as served CSS."""
  cases = _css_cases()
  assert len(cases) >= 20
  for case in cases:
    assert _ensure_core_vars(case["css"]) == case["expected"], case["name"]
    assert theme._theme_bg(case["expected"]) == case["bg"], case["name"]


def test_owner_declarations_always_win_and_every_core_var_resolves():
  for case in _css_cases():
    if case["owner"] is None:
      continue  # unsupported syntax: the oracle cannot lex it either
    resolved = _resolve_root(case["expected"])
    assert CORE_VARS <= set(resolved), f'{case["name"]}: missing {CORE_VARS - set(resolved)}'
    for name, value in case["owner"].items():
      assert resolved[name] == value, f'{case["name"]}: {name} resolved to {resolved[name]}'
    when = _resolve_root(case["expected"], conditions_match=True)
    for name, value in case["ownerWhenConditionsMatch"].items():
      assert when[name] == value, f'{case["name"]} (conditions match): {name}'


def test_owner_prelude_statements_survive_byte_for_byte():
  """Every owner @charset/@import/@layer statement appears verbatim in
  the served CSS, in order, with the complete generated block after them."""
  statement = re.compile(r"@(?:charset|import|layer)\b[^{]*?;(?=\s*(?:@|:|/|$))", re.S)
  for case in _css_cases():
    css, out = case["css"], case["expected"]
    position = 0
    for stmt in statement.findall(css):
      at = out.find(stmt, position)
      assert at >= 0, f'{case["name"]}: {stmt!r} not intact'
      position = at + len(stmt)
    block = out[out.index(theme.INJECTED_DEFAULTS_MARKER):]
    block = block[:block.index("}\n}\n")]
    assert CORE_VARS <= set(_vars(block)), case["name"]


@pytest.mark.parametrize("url", [r"https://example.test/a\);b.css", r"https://example.test/a\"b;c.css"])
def test_an_escape_inside_an_unquoted_import_url_is_not_structure(url):
  statement = f"@import url({url});"
  out = _ensure_core_vars(f"{statement}\n:root {{ --accent: #00ffff; }}\n")
  # The import stays whole, the complete block follows it, and the owner wins.
  assert out.startswith(f"@layer {theme.DEFAULTS_LAYER};\n{statement}/* {theme.INJECTED_DEFAULTS_MARKER}")
  resolved = _resolve_root(out)
  assert CORE_VARS <= set(resolved)
  assert resolved["--accent"] == "#00ffff"


def test_a_fake_declaration_inside_a_string_suppresses_nothing():
  css = ':root {\n  --bg: #0d0d0d;\n  --note: " --text: #ffffff; --accent: red;";\n}\n'
  resolved = _resolve_root(_ensure_core_vars(css))
  assert resolved["--text"] == _shipped("dark")["--text"]
  assert resolved["--accent"] == "#8b6cf7"


def test_conditional_only_base_has_a_default_and_the_owner_override():
  css = ":root { --bg: #0d0d0d; }\n@media (prefers-contrast: more) { :root { --accent: #00ffff; } }\n"
  out = _ensure_core_vars(css)
  assert _resolve_root(out)["--accent"] == "#8b6cf7"
  assert _resolve_root(out, conditions_match=True)["--accent"] == "#00ffff"


def test_generated_layer_is_declared_first_and_its_block_follows_imports():
  css = '@import url("https://fonts.example.test/a.css");\n:root { --bg: #f0eeeb; }\n.x { gap: 1px; }\n'
  out = _ensure_core_vars(css)
  # The defaults layer is declared before any owner statement (weakest
  # layer); its block follows the owner's imports (CSS requires @import first).
  assert out.startswith(f"@layer {theme.DEFAULTS_LAYER};\n" + '@import url("https://fonts.example.test/a.css");/* '
                        + theme.INJECTED_DEFAULTS_MARKER)
  assert out.endswith(":root { --bg: #f0eeeb; }\n.x { gap: 1px; }\n")
  assert out.count(theme.INJECTED_DEFAULTS_MARKER) == 1


def test_stale_generated_block_is_replaced_not_kept_active():
  stale = (":root { --bg: #0d0d0d; --accent-fg: #000000; }\n.keep { gap: 4px; }\n"
           f"/* {theme.INJECTED_DEFAULTS_MARKER} */\n:root {{ --accent-fg: #ffffff; }}\n.after {{ gap: 2px; }}\n")
  served = _ensure_core_vars(stale)
  assert served.count(theme.INJECTED_DEFAULTS_MARKER) == 1
  assert ":root { --accent-fg: #ffffff; }" not in served
  assert ".keep { gap: 4px; }" in served and ".after { gap: 2px; }" in served
  resolved = _resolve_root(served)
  assert resolved["--accent-fg"] == "#000000"
  assert _contrast("#000000", resolved["--danger-fill"]) >= 4.5


@pytest.mark.parametrize("css", [
  ":root, html { --accent: #e11d48; }",
  "html { --accent: #e11d48; }",
  "body { --accent: #e11d48; }",
  "[data-theme=dark] { --accent: #e11d48; }",
  "@media (min-width: 1px) { :root { --accent: #e11d48; } }",
  ":root { --accent: #e11d48; }\n:root { .x { --accent: #e11d48; } }",
])
def test_a_base_set_where_the_scanner_cannot_follow_keeps_var_roles(css):
  """Roles derived from the shipped purple would pair purple buttons with
  the owner's accent dots; `var(--accent)` follows the owner's colour."""
  defaults = theme.theme_defaults_for_css(css)
  assert defaults["--accent-text"] == defaults["--accent-fill"] == "var(--accent)"
  assert defaults["--danger-fill"] == _shipped("dark")["--danger-fill"]


def test_serving_is_idempotent():
  for case in _css_cases():
    assert _ensure_core_vars(case["expected"]) == case["expected"], case["name"]


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_partial_theme_resolves_the_shipped_roles_of_its_mode(mode):
  bg = _shipped(mode)["--bg"]
  resolved = _resolve_root(_ensure_core_vars(f":root {{ --bg: {bg}; }}\n"))
  for role in (*TEXT_ROLES, *FILL_ROLES):
    assert resolved[role] == _shipped(mode)[role]


def test_custom_accent_roles_follow_the_theme_not_the_brand_purple():
  css = ":root { --bg: #ffffff; --surface: #ffffff; --surface-2: #f4f4f5; --accent: #0ea5e9; }\n"
  resolved = _resolve_root(_ensure_core_vars(css))
  assert resolved["--accent-text"] not in (_shipped("dark")["--accent-text"], _shipped("light")["--accent-text"])
  for surface in ("#ffffff", "#f4f4f5"):
    assert _contrast(resolved["--accent-text"], surface) >= 4.5
  assert _contrast(resolved["--accent-fg"], resolved["--accent-fill"]) >= 4.5
  assert _contrast(resolved["--accent-fg"], resolved["--accent-fill-hover"]) >= 4.5


def test_theme_bg_is_the_owner_winning_root_value():
  assert theme._theme_bg(_ensure_core_vars(":root { --bg: #102030; }\n:root { --bg: #f0eeeb; }\n")) == "#f0eeeb"
  # With no plain-:root --bg, the first hex --bg declared anywhere, as for the mode.
  assert theme._theme_bg(_ensure_core_vars(".x { --bg: #ffffff; }\n")) == "#ffffff"
  assert theme._theme_bg(_ensure_core_vars(".x { gap: 1px; }\n")) == "#000000"


def test_role_cases():
  cases = json.loads(ROLE_CASES.read_text(encoding="utf-8"))
  assert len(cases) >= 10
  for case in cases:
    assert theme.theme_role_vars(case["declared"], case["mode"]) == case["expected"], case["name"]


def test_parsed_channels_round_half_up_and_translucency_is_unsupported():
  assert theme._parse_css_rgb("rgb(10.5 100.5 200.5)") == (11, 101, 201)
  assert theme._parse_css_rgb("rgba(1, 2, 3, 0.5)") is None
  assert theme._parse_css_rgb("rgb(1 2 3 / 100%)") == (1, 2, 3)


# --- composed states, read from the consuming CSS -----------------------------
#
# Each state's colour and background are read from the rule that paints it,
# then evaluated against the shipped palette the way CSS composites them
# (var() fallbacks, color-mix in srgb with premultiplied alpha, source-over the
# backdrop). Editing one of these rules re-tests it; nothing here restates a
# recipe by hand.
#
# Recorded exception, not a pass: truly disabled controls (`:disabled`, e.g.
# .qcard__submit at opacity .4, .secure-card__submit at .55) are dimmed below
# 4.5:1 on purpose; WCAG 1.4.3 exempts inactive components. An operable
# control that only looks unavailable (.qcard__submit--incomplete) is not
# exempt and is checked below.

SRC = REPO / "frontend" / "src"


def _rule(path: str, selector: str) -> str:
  css = (SRC / path).read_text(encoding="utf-8")
  m = re.search(r"(?:^|[}\n])\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
  assert m, f"{selector} not found in {path}"
  return m.group(1)


def _prop(block: str, name: str) -> str:
  values = re.findall(r"(?:^|[;{\s])" + re.escape(name) + r"\s*:\s*([^;]+)", block)
  assert values, f"{name} missing"
  return re.sub(r"/\*.*?\*/", "", values[-1]).strip()


def _split_args(text: str) -> list[str]:
  parts, depth, cur = [], 0, ""
  for ch in text:
    if ch == "(":
      depth += 1
    elif ch == ")":
      depth -= 1
    if ch == "," and depth == 0:
      parts.append(cur.strip())
      cur = ""
    else:
      cur += ch
  return parts + [cur.strip()]


def _eval_color(expr: str, palette: dict[str, str]):
  """(r, g, b, alpha) for the CSS colour expressions these rules use."""
  expr = expr.strip()
  if expr.startswith("var(") and expr.endswith(")"):
    name, *fallback = _split_args(expr[4:-1])
    if name in palette:
      return _eval_color(palette[name], palette)
    assert fallback, f"unresolved {name}"
    return _eval_color(fallback[0], palette)
  if expr.startswith("color-mix(") and expr.endswith(")"):
    space, a, b = _split_args(expr[len("color-mix("):-1])
    assert space == "in srgb"
    m = re.fullmatch(r"(.*\S)\s+([\d.]+)%", a)
    p = float(m.group(2)) / 100
    x, y = _eval_color(m.group(1), palette), _eval_color(b, palette)
    alpha = p * x[3] + (1 - p) * y[3]
    rgb = [(p * x[3] * x[k] + (1 - p) * y[3] * y[k]) / alpha if alpha else 0 for k in range(3)]
    return (*rgb, alpha)
  if expr == "transparent":
    return (0, 0, 0, 0)
  named = {"black": "#000000", "white": "#ffffff", "#fff": "#ffffff"}
  if expr in named:
    return _eval_color(named[expr], palette)
  m = re.fullmatch(r"rgba\(([^)]*)\)", expr)
  if m:
    r, g, b, a = (float(v) for v in m.group(1).split(","))
    return (r, g, b, a)
  rgb = theme._parse_css_rgb(expr)
  assert rgb, f"unsupported colour {expr}"
  return (*rgb, 1.0)


def _over(top, backdrop) -> str:
  a = top[3]
  return "#" + "".join(
    f"{theme._round_half_up(top[k] * a + backdrop[k] * (1 - a)):02x}" for k in range(3)
  )


def _composed_states():
  user = _rule("index.css", ".chat__text--user")
  chat = "components/ChatView/ChatView.css"
  # Settings' buttons are drawn by the shell's one Button (ui/Button.css).
  settings_btn = _rule("components/ui/Button.css", ".settings__btn")
  settings_hover = _rule("components/ui/Button.css",
                         '.settings__btn:where(:hover:not(:disabled):not([aria-disabled="true"]))')
  keys_danger = _rule("components/SettingsView/KeysSection.css", ".settings__btn.settings-keys__danger")
  # The provider sign-in action is the shell's one Button, filled.
  pa_btn = _rule("components/ui/Button.css", ".m-btn,\n.settings__btn")
  # The credits screens: a pack and the chosen one, the balance card (whose
  # gradient is brightest where it starts), and their one main action.
  credits = "components/SettingsView/WalletSection.css"
  pack_price = _prop(_rule(credits, ".credits-pack__price"), "color")
  card_glow = re.search(r"color-mix\((?:[^()]|\([^()]*\))*\)", _prop(_rule(credits, ".credits-hero"), "background")).group(0)
  credits_main = _rule(credits, ".settings__btn.credits__main")
  # A model picker's row (chat and Settings' sheets): ui/ModelOption.css.
  model_row = _rule("components/ui/ModelOption.css", ".model-option")
  model_selected = _rule("components/ui/ModelOption.css", ".model-option--selected")
  model_selected_hover = _rule("components/ui/ModelOption.css", ".model-option--selected:hover")
  queued_row = _rule(chat, ".queued__row--in-composer")
  queued_label = _rule(chat, ".queued__in-composer")
  # The attention nudges wear the composer's shared glass, whose pigment is
  # declared on the foot.
  nudge = _rule(chat, ".chat__question-nudge")
  glass_fill = _prop(_rule(chat, ".chat__pill,\n.chat__plus,\n.chat__question-nudge,\n.chat__jump-latest::before"),
                     "background-color")
  m = re.fullmatch(r"var\((--[\w-]+)\)", glass_fill)
  assert m, f"question nudge fill is not one foot variable: {glass_fill}"
  question_fill = _prop(_rule(chat, ".chat__foot"), m.group(1))
  question_hover = _rule(chat, ".chat__question-nudge:hover")
  receipt = _rule("components/ChatView/SecureInputCard.css", ".secure-card__receipt")
  reveal = _rule("components/ChatView/SecureInputCard.css", ".secure-card--reveal .secure-card__receipt")
  qcard = _rule("components/ChatView/QuestionCard.css", ".qcard")
  submit = _rule("components/ChatView/QuestionCard.css", ".qcard__submit")
  incomplete = _rule("components/ChatView/QuestionCard.css", ".qcard__submit--incomplete")
  action = _rule("components/ChatView/markdown/AppBlock.css", ".md-app-block__action")
  primary = _rule("components/Drawer/UninstalledApps.css", ".uninstalled-popover__btn--primary")
  pressed = _rule("components/ChatView/markdown/AppBlock.css", '.md-app-block__action[aria-pressed="true"]')
  side_primary = _rule("components/ChatView/SideQuestionCard.css", ".side-question__button--primary")
  update_primary = _rule("components/NotificationsView/NotificationsView.css", ".notifications__update-action--primary")
  update_badge = _rule("components/NotificationsView/NotificationsView.css", ".notifications__update-badge")
  install_primary = _rule("components/Drawer/InstallSheet.css", ".is__btn--primary")
  # The share sheet's main action is the shell's one Button, filled.
  share_primary = _rule("components/ui/Button.css", ".m-btn,\n.settings__btn")
  peer_kind = _rule(chat, ".chat__peer-kind--request,\n.chat__peer-kind--finding,\n.chat__peer-kind--handoff")
  suggested = _rule("components/ChatView/SharedFolderUploadPrompt.css", ".upload-folder-prompt__share")
  # The Brain menu is the composer's glass made opaque (declared on the foot);
  # a hovered row darkens over it, and its grey second line darkens with it.
  menu_panel = _prop(_rule(chat, ".chat__foot"), "--composer-panel")
  menu = _rule(chat, ".composer-popover")
  menu_hover = _prop(menu, "--composer-popover-hover").replace("var(--composer-panel)", menu_panel)
  assert "var(--composer-popover-sub-hover)" in _rule(chat, ".composer-popover__row:hover .composer-popover__row-sub")
  assert "var(--composer-popover-sub-hover)" in _rule(
    chat, ".composer-popover .model-option:not(.model-option--selected):hover .model-option__sub")
  # The Goal, Waiting and queued cards sit on the same panel. A hovered row
  # takes a text wash, an opened queued message a quieter tint, and the one
  # open in the chat box a stronger one; each darkens the row's grey text.
  foot = _rule(chat, ".chat__foot")
  row_muted = _prop(foot, "--foot-row-muted")
  hover_rows = re.search(r"\.chat__progress-rail > \.chat__progress-step--toggle:hover,[^{]*\{([^}]*)\}",
                         (SRC / chat).read_text(encoding="utf-8")).group(1)
  assert "--muted: var(--foot-row-muted)" in hover_rows
  row_wash = _prop(hover_rows, "--foot-row-wash")
  opened = _rule(chat, ".queued__row:has(> .chat__foot-rise)")
  assert "--muted: var(--foot-row-muted)" in opened
  opened_tint = _prop(opened, "background-color")
  queued_row_fill = _prop(queued_row, "background-color")
  assert "--muted: var(--foot-row-muted)" in queued_row
  # A helper row in the Waiting card: hovered, open, and open under the pointer.
  helper_open = _rule(chat, '.chat__helper-list .chat__subagent[aria-expanded="true"]')
  assert "--muted: var(--foot-row-muted)" in helper_open
  helper_open_fill = _prop(helper_open, "background")
  assert "--muted: var(--foot-row-muted)" in _rule(chat, ".chat__helper-list .chat__subagent--openable:hover")
  helper_hover_fill = _prop(_rule("components/ChatView/SubagentChips.css", ".chat__subagent--openable:hover"), "background")

  def under(fill):
    percent = re.search(r"([\d.]+)%", fill).group(1)
    return f"color-mix(in srgb, var(--text) {percent}%, {menu_panel})"
  badges = [
    (f"app-block {tone} badge", _rule("components/ChatView/markdown/AppBlock.css", f".md-app-block__badge.is-{tone}"))
    for tone in ("success", "attention", "danger", "accent")
  ]
  # (label, text colour expr, background expr, backdrop expr)
  return [(label, _prop(rule, "color"), _prop(rule, "background"), "var(--bg)") for label, rule in badges] + [
    # A hovered tab (unselected) shows its text on the hover fill.
    ("hovered tab", _prop(_rule("components/Shell/Shell.css", ".shell__tab:not(.shell__tab--active):hover .shell__tab-open"), "color"),
     _prop(_rule("components/Shell/Shell.css", ".shell__tab:not(.shell__tab--active):hover"), "background"), "var(--bg)"),
    # A resting unselected tab: muted text on the page.
    ("resting tab", _prop(_rule("components/Shell/Shell.css", ".shell__tab-open"), "color"),
     "transparent", "var(--bg)"),
    # The selected row is a bold title on the selected-tab fill.
    ("active drawer row", _prop(_rule("components/Drawer/Drawer.css", ".drawer__item:is(.drawer__item--active, [data-menu-open])"), "color"),
     _prop(_rule("components/Drawer/Drawer.css", ".drawer__item:is(.drawer__item--active, [data-menu-open])"), "background"), "var(--bg)"),
    ("question nudge at rest", _prop(nudge, "color"), question_fill, "var(--bg)"),
    ("question nudge hover", _prop(nudge, "color"), _prop(question_hover, "background-color"), "var(--bg)"),
    ("secure receipt (green)",
     _prop(_rule("components/ChatView/SecureInputCard.css", ".secure-card__receipt strong"), "color"),
     _prop(receipt, "background"), "var(--surface)"),
    ("secure receipt (danger)",
     _prop(_rule("components/ChatView/SecureInputCard.css", ".secure-card--reveal .secure-card__receipt strong"), "color"),
     _prop(reveal, "background"), "var(--surface)"),
    ("user bubble", _prop(user, "color"), _prop(user, "background"), "var(--bg)"),
    ("settings primary button", _prop(settings_btn, "color"), _prop(settings_btn, "background"), "var(--surface)"),
    ("settings primary button hover", _prop(settings_btn, "color"), _prop(settings_hover, "background"), "var(--surface)"),
    ("credit pack price", pack_price, _prop(_rule(credits, ".credits-pack"), "background"), "var(--bg)"),
    ("chosen credit pack price", pack_price, _prop(_rule(credits, ".credits-pack--on"), "background"), "var(--bg)"),
    ("balance card text", _prop(_rule(credits, ".credits-hero__sub"), "color"), card_glow, "var(--bg)"),
    ("credits main button", _prop(credits_main, "--btn-ink"), _prop(credits_main, "--btn-fill"), "var(--bg)"),
    ("credits main button hover", _prop(credits_main, "--btn-ink"), _prop(credits_main, "--btn-fill-hover"), "var(--bg)"),
    ("keys delete-for-good hover", _prop(keys_danger, "color"),
     _prop(_rule("components/SettingsView/KeysSection.css",
                 '.settings__btn.settings-keys__danger:hover:not(:disabled):not([aria-disabled="true"])'),
           "background"),
     "var(--surface)"),
    ("provider sign-in primary", _prop(pa_btn, "color"), _prop(pa_btn, "background"), "var(--bg)"),
    ("provider sign-in primary hover", _prop(pa_btn, "color"),
     _prop(settings_hover, "background"),
     "var(--bg)"),
    ("selected model row", _prop(model_row, "color"), _prop(model_selected, "background"), "var(--surface)"),
    ("selected model row hover", _prop(model_row, "color"), _prop(model_selected_hover, "background"), "var(--surface)"),
    ("queued message open in the composer", _prop(queued_label, "color"), queued_row_fill, menu_panel),
    ("queued message open in the composer, its grey text", row_muted, queued_row_fill, menu_panel),
    ("queued message open in the composer, hovered", row_muted, row_wash, under(queued_row_fill)),
    ("hovered foot row's grey text", row_muted, row_wash, menu_panel),
    ("opened queued message's grey text", row_muted, opened_tint, menu_panel),
    ("opened queued message, hovered", row_muted, row_wash, under(opened_tint)),
    ("hovered helper row's grey text", row_muted, helper_hover_fill, menu_panel),
    ("open helper row's grey text", row_muted, helper_open_fill, menu_panel),
    ("open helper row, hovered", row_muted, row_wash, under(helper_open_fill)),
    ("question submit", _prop(submit, "color"), _prop(submit, "background"), "var(--surface)"),
    ("question submit hover", _prop(submit, "color"),
     _prop(_rule("components/ChatView/QuestionCard.css",
                 ".qcard__submit:hover:not(:disabled):not(.qcard__submit--incomplete)"), "background"),
     "var(--surface)"),
    ("incomplete question submit", _prop(incomplete, "color"), _prop(incomplete, "background"),
     _prop(qcard, "background")),
    ("app-block action", _prop(action, "color"), _prop(action, "background"), "var(--bg)"),
    ("app-block action hover", _prop(action, "color"),
     _prop(_rule("components/ChatView/markdown/AppBlock.css", ".md-app-block__action:hover"), "background"),
     "var(--bg)"),
    ("pressed app-block action", _prop(pressed, "color"), _prop(pressed, "background"), "var(--bg)"),
    ("uninstalled app primary", _prop(primary, "color"), _prop(primary, "background"), "var(--surface)"),
    ("uninstalled app primary hover", _prop(primary, "color"),
     _prop(_rule("components/Drawer/UninstalledApps.css",
                 ".uninstalled-popover__btn--primary:hover:not(:disabled)"), "background"),
     "var(--surface)"),
    # The inverted main-action pair (--strong-fill/--strong-fg) on the page.
    ("main action (strong fill)", "var(--strong-fg)", "var(--strong-fill)", "var(--bg)"),
    # The neutral primary buttons and grey tags that replaced purple fills.
    ("side question primary", _prop(side_primary, "color"), _prop(side_primary, "background"), "var(--surface)"),
    ("side question primary hover", _prop(side_primary, "color"),
     _prop(_rule("components/ChatView/SideQuestionCard.css", ".side-question__button--primary:hover"), "background"),
     "var(--surface)"),
    ("notification update primary", _prop(update_primary, "color"), _prop(update_primary, "background"), "var(--bg)"),
    ("install sheet primary", _prop(install_primary, "color"), _prop(install_primary, "background"), "var(--surface)"),
    ("share sheet primary", _prop(share_primary, "color"), _prop(share_primary, "background"), "var(--surface)"),
    ("peer note kind tag", _prop(peer_kind, "color"), _prop(peer_kind, "background"), "var(--surface)"),
    ("update badge", _prop(update_badge, "color"), _prop(update_badge, "background"), "var(--bg)"),
    ("suggested upload choice", "var(--text)", _prop(suggested, "background"), "var(--surface)"),
    ("Brain menu row subtitle", _prop(_rule(chat, ".composer-popover__row-sub"), "color"), "transparent", menu_panel),
    ("hovered Brain menu row or model subtitle", _prop(menu, "--composer-popover-sub-hover"), menu_hover, menu_panel),
  ]


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_composed_states_read_at_4_5_on_their_real_backgrounds(mode):
  palette = _shipped(mode)
  failures = []
  for label, fg, bg, backdrop in _composed_states():
    base = _eval_color(backdrop, palette)
    assert base[3] == 1, f"{label}: backdrop must be opaque"
    surface = _over(_eval_color(bg, palette), base)
    text = _over(_eval_color(fg, palette), _eval_color(surface, palette))
    ratio = _contrast(text, surface)
    if ratio < 4.5:
      failures.append(f"{label}: {text} on {surface} = {ratio:.2f}")
  assert not failures, f"{mode}: " + "; ".join(failures)


@pytest.mark.parametrize("mode", ["dark", "light"])
def test_an_attached_card_keeps_a_visible_edge_in_the_see_through_field(mode):
  """A file or image card's fill nearly matches the field's, so its edge carries its outline.

  The edge is drawn from the text colour and must stand out from the field more
  clearly than the theme's --border-light hairline would, and by at least 1.2:1.
  A failed upload keeps its danger edge instead (see the selector)."""
  palette = _shipped(mode)
  chat = "components/ChatView/ChatView.css"
  field = _over(_eval_color(_prop(_rule("index.css", ".drawer, .chat__input-row"), "--composer-fill"), palette),
                _eval_color("var(--bg)", palette))
  edge = _over(_eval_color(_prop(_rule(chat, ".chat__pill .chat__attach-card:not(.chat__attach-card--error)"), "border-color"), palette),
               _eval_color(field, palette))
  hairline = _over(_eval_color("var(--border-light)", palette), _eval_color(field, palette))
  ratio = _contrast(edge, field)
  assert ratio > _contrast(hairline, field), f"{mode}: the edge reads no better than --border-light"
  assert ratio >= 1.2, f"{mode}: card edge {edge} on field {field} = {ratio:.2f}"
