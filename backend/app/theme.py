"""Single source of truth for the default theme.

Theme-as-data handoff: the server serializes the effective theme
({css,bg,mode}, see `theme_data`) into the page's
`<script type="application/json" id="__mobius-theme__">` slot, and the
CLIENT paints it (src/lib/applyTheme.js). The server no longer injects a
`<style>` block into the served HTML. The default below is used when no
`/data/shared/theme.css` exists; the shell's index.css and
app-frame.html should NOT define their own :root variables — they come
from here.
"""

import functools
import hashlib
import json
import logging
import math
import re
import shutil
import threading
import time
from html import escape as html_escape
from pathlib import Path
from typing import NamedTuple

_log = logging.getLogger(__name__)

# The secondary-surface token was renamed --surface2 -> --surface-2 with no
# compatibility alias. `migrate_theme_surface2_token` rewrites a saved theme once
# at boot; the lookahead matches only the exact legacy token, never a longer name.
_LEGACY_SURFACE2_RE = re.compile(r"--surface2(?![\w-])")

DEFAULT_THEME = """\
:root {
  /* Opaque fill colors — set by many shell components as solid
     backgrounds (.shell paints --bg across the viewport, chat
     bubbles + drawer + banners paint --surface / --surface-2,
     borders are 1px lines on top of those surfaces). Keep these
     SOLID — making them rgba(..., <1) lets whatever sits behind
     bleed through and makes text unreadable.

     Palette neutralized in 2026-05: dropped the slight blue tint
     (--bg #0d0f14 → #0d0d0d, surfaces same step) so the dark
     mode reads as a true charcoal stack rather than blue-grey.
     2026-11: --bg #0d0d0d → #000000, a true black page; the
     surfaces stay one step lighter, so depth still comes from
     lighter panels rather than shadows. */
  --bg: #000000;
  --surface: #171717;
  --surface-2: #212121;
  --border: #2a2a2a;
  --border-light: #1f1f1f;

  /* Text colors — paint on top of the opaque fills above.
       2026-05-26: --muted #6b6b76 (~3.8:1 vs --bg, failed AA)
         → #9b9b9b (~6.4:1)
       2026-05-27: --muted #9b9b9b → #a8a8a8 (~6.1:1 on --surface-2
         #212121, was ~5.2:1 — comfortable AA on raised surfaces
         for the small text used in section labels and provider
         status indicators).
       2026-12: --text #ececec → #f5f5f5 (17.8:1 → 19.3:1 on the black
         page): reply text reads whiter without pure white's glare;
         --muted is unchanged. */
  --text: #f5f5f5;
  --muted: #a8a8a8;

  /* Accent palette. --accent is the brand mark (KEEP the purple) and
     the all-purpose accent for dots, borders, focus rings and washes;
     --accent-dim is allowed to be translucent because it's used as a
     glow, not as a fill. Button fills use the roles below. The shell's
     chrome uses the neutral roles by default: its text, labels and links
     take --text / --muted (a link is marked by an underline), and accent
     is reserved for small marks. */
  --accent: #8b6cf7;
  --accent-hover: #7c5ce6;
  --accent-dim: rgba(139, 108, 247, 0.14);

  /* The foreground for text/icons on a role FILL: --accent-fill,
     --accent-fill-hover, --danger-fill and --green-fill each carry it at
     >= 4.5:1. On the legacy --accent itself white is only ~3.8:1 (large
     text and icons only), which is why the fills exist. A theme that
     changes --accent to a light colour gets a dark --accent-fg and fills
     derived to match unless it declares its own. */
  --accent-fg: #ffffff;

  /* Status colors: all-purpose like --accent (dots, borders, washes).
     --warning is also text-safe. */
  --danger: #f87171;
  --green: #10b981;
  --warning: #d8922f;

  /* Text-safe roles: >= 4.5:1 on --bg, --surface and --surface-2 of
     this mode. The status roles serve status labels. --accent-text is
     kept for existing themes, apps and icons; the shell's own text and
     links default to --text (links underlined). */
  --accent-text: #957cf8;
  --danger-text: #f87171;
  --green-text: #10b981;
  --warning-text: #d8922f;

  /* Fill roles for buttons and badges, labelled with --accent-fg. The
     action fill is a slightly deeper brand purple; hover/pressed deepens
     it further so every state keeps >= 4.5:1. */
  --accent-fill: #7c5ce6;
  --accent-fill-hover: #7053cf;
  --danger-fill: #dc2626;
  --green-fill: #047857;
  /* A warning bar fill (no label on it). Intentionally independent of the
     warning base colour: the same orange in both modes, so the light theme's
     darker, text-safe warning never turns the bar brown. */
  --warning-fill: #d8922f;

  /* Neutral roles: purple marks a detail, never an area. Buttons, selected
     rows and the main action of a screen are painted from the theme's own
     neutrals, so they follow any palette and both modes without a value per
     mode. --btn-fill is the usual primary button (with a --btn-edge hairline
     and a bold --text label), --sel-fill a selected row, tab or chip (always
     paired with weight or a check mark, never colour alone), --hover-wash a
     hover tint, --focus-edge the border and 1px ring of a focused field
     (>= 3:1 on --bg in both shipped modes; only ~2.3:1 against the resting
     --border in light mode, hence the ring), and --strong-fill/--strong-fg
     an inverted circle for a screen's one main action. --accent stays for small marks:
     unread dots, count badges, progress, spinners, focus rings and the brand. */
  --btn-fill: var(--surface-2);
  --btn-fill-hover: color-mix(in srgb, var(--surface-2) 88%, var(--text));
  --btn-edge: color-mix(in srgb, var(--text) 12%, transparent);
  --sel-fill: var(--surface-2);
  --hover-wash: color-mix(in srgb, var(--text) 6%, transparent);
  --focus-edge: color-mix(in srgb, var(--text) 40%, var(--border));
  --strong-fill: var(--text);
  --strong-fg: var(--bg);

  /* Typography: each platform's own UI font (San Francisco on Apple, Segoe UI
     on Windows, Roboto on Android), so one face covers every script; code keeps
     JetBrains Mono with the platform monospace fonts behind it. */
  --font: -apple-system, BlinkMacSystemFont, system-ui, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
  --mono: 'JetBrains Mono', 'JetBrains Mono Fallback', ui-monospace, 'SF Mono', Menlo, Consolas, 'Roboto Mono', 'Liberation Mono', monospace;
}
"""


def get_theme_css(data_dir: str) -> str:
  """Returns the active EFFECTIVE theme CSS — the user override (or the
  built-in default), always augmented so every core variable the shell
  relies on is present.

  The `_ensure_core_vars` augment is what makes a partial theme.css
  safe: a file defining only --bg/--text still resolves --accent /
  --surface / --danger to readable defaults instead of dropping every
  CSS property that references them. Augmenting HERE — at the single
  effective-theme getter — means every consumer gets a complete theme:
  the SPA's `GET /api/theme` fetch, the app-frame iframe, and the
  `__mobius-theme__` data slot alike.

  Historically the augment ran ONLY at HTML-render time (the old
  server-side `<style>` injection); the SPA then re-fetched the RAW override
  via /api/theme and applied it LAST in the cascade, nullifying the
  server-augmented block. That was the "light mode completely broken"
  bug once a light/dark toggle had stripped theme.css down to its
  structural tokens (no --accent/--danger/--green). The raw,
  un-augmented override is still available verbatim at
  /api/storage/shared/theme.css for editors that want the source.
  """
  source = _theme_source(data_dir)
  custom = _custom_css(data_dir, source if source is not None else DEFAULT_THEME,
                       _theme_mode_for(data_dir, source))
  return _effective_css(source, custom)


def _effective_css(source: str | None, custom: str = "") -> str:
  """The served CSS for a `_theme_source` result, with the Settings
  customization rule (`theme_custom.css_for`) laid over it when there is one."""
  if custom:
    return _ensure_core_vars((source if source is not None else DEFAULT_THEME) + custom)
  return _ensure_core_vars(source) if source is not None else DEFAULT_THEME


def _custom_css(data_dir: str, source: str, mode: str) -> str:
  """The customization rule for `source` in `mode`, or "" when none is saved."""
  from app import theme_custom

  values = theme_custom.read(data_dir)
  return theme_custom.css_for(values, source, mode) if values else ""


def _read_theme_source(data_dir: str) -> str | None:
  """Saved stylesheet, or None for an absent/empty override.

  Only a byte-zero BOM is a file signature. CSS whitespace is deliberately
  narrower than Unicode whitespace: NBSP and an interior FEFF are content.
  Raw-bytes writes and shell edits can store a file that is not UTF-8, which
  raises `UnicodeDecodeError`; `_theme_source` is the serving form.
  """
  theme_path = Path(data_dir) / "shared" / "theme.css"
  try:
    # A mode switch must not silently normalize CRLF/lone CR in owner CSS.
    with open(theme_path, encoding="utf-8", newline="") as f:
      source = f.read()
  except FileNotFoundError:
    return None
  if source.removeprefix("\ufeff").strip(_CSS_WS):
    return source
  return None


def _theme_source(data_dir: str) -> str | None:
  """The owner's theme.css as served, or None when DEFAULT_THEME paints
  instead: no file, an empty one, or one that is not UTF-8.  Serving the
  default for the last keeps the shell (and `?reset-theme=1`) reachable."""
  try:
    return _read_theme_source(data_dir)
  except UnicodeDecodeError:
    _log.warning("theme.css is not valid UTF-8; serving the default theme")
    return None


def _served_theme(owner_css: str) -> dict:
  """The `{css, bg}` the server serves for `owner_css` as theme.css."""
  css = _ensure_core_vars(owner_css)
  return {"css": css, "bg": _theme_bg(css)}


def get_bg_color(data_dir: str) -> str:
  """Extracts the --bg color for use in the manifest."""
  return load_effective_theme(data_dir).bg


def get_theme_mode(data_dir: str) -> str:
  """Returns the active theme mode ("dark" or "light").

  Used by any server-rendered surface that needs to mirror the SPA's theme
  without re-parsing the CSS.  See `_theme_mode_for`.
  """
  return _theme_mode_for(data_dir, _theme_source(data_dir))


def _theme_mode_for(data_dir: str, source: str | None) -> str:
  """The mode of the theme served for `source` (`_theme_source`).

  While DEFAULT_THEME paints (no usable theme.css) it is "dark", the mode
  of that palette, whatever an earlier switch saved: a reset, a removed or
  emptied file, or one that is not UTF-8 must not label the dark default
  light.  Otherwise it is `/data/shared/theme-mode` (a JSON-encoded string),
  written by `set_theme_mode` on every light/dark switch, falling back to
  "dark" -- the historical default -- when that file is missing, unreadable,
  or holds an unrecognized value.
  """
  if source is None:
    return "dark"
  path = Path(data_dir) / "shared" / "theme-mode"
  if not path.exists():
    return "dark"
  try:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
      return "dark"
    # Storage layer stores values as JSON strings, so an extra
    # decode peels the quotes. Direct strings (legacy writes) work
    # too via the fallback.
    try:
      mode = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
      mode = raw
    if mode in ("dark", "light"):
      return mode
  except (OSError, UnicodeDecodeError):
    pass
  return "dark"


# =============================================================
# THEME REVERSIBILITY AFFORDANCES
# =============================================================
# A theme that makes the shell unresponsive (full-screen overlay,
# pointer-events: none on the root, opaque ::before with z-index
# 99999, etc.) traps the user inside a broken UI. The recovery
# story is: (a) the prior theme.css is snapshotted automatically
# before every overwrite, so the agent never silently destroys
# work; (b) an operator root shell can move theme.css aside so
# DEFAULT_THEME paints again; (c) the main shell honors
# `?reset-theme=1` in the URL for cases where
# the user can reach `/` from the address bar but can't click
# anything inside the page.
#
# This is the "build for reversibility, not prevention" lever from
# the design philosophy. The theme is allowed to break the UI;
# repair is trivial and reachable from outside the broken state.


def snapshot_theme_if_present(data_dir: str) -> str | None:
  """Copies the current theme.css to theme.css.bak-<ts> if it exists.

  Returns the absolute path of the backup, or None when there was
  nothing to snapshot. The convention (`theme.css.bak-<unix-ts>`
  alongside the live file) matches the informal pattern already
  present in `/data/shared/` from agent-driven swaps; this helper
  makes it automatic so the agent never has to remember.

  Idempotent on a missing source. Two snapshots within the same
  second overwrite each other (timestamp granularity); this is the
  same granularity the agent already uses informally and is fine
  for a recovery audit trail — the goal is "previous version is
  preserved," not "every keystroke."

  Only the newest few snapshots are kept. `*.bak-*` is gitignored in
  /data, so these files are the ONLY instant local recovery copies —
  but deep history already lives in the /data git safety net, and an
  unbounded pile (hundreds of files after a theme-editing session)
  buries the useful recent ones.
  """
  src = Path(data_dir) / "shared" / "theme.css"
  if not src.exists():
    return None
  ts = int(time.time())
  dst = src.with_name(f"theme.css.bak-{ts}")
  shutil.copy2(src, dst)
  _prune_theme_snapshots(src.parent)
  return str(dst)


# Instant-recovery depth: enough to survive a burst of bad edits in
# one session; anything older is recoverable from /data git history.
THEME_SNAPSHOT_KEEP = 5


def _prune_theme_snapshots(shared_dir: Path) -> None:
  """Deletes all but the newest THEME_SNAPSHOT_KEEP theme snapshots.

  Sort key is the embedded unix timestamp (filename suffix), not
  mtime — copy2 preserves the SOURCE file's mtime, so mtime ordering
  would reflect when the theme was edited, not when it was snapshot.
  Non-integer suffixes (hand-made backups) are left untouched.
  """
  snapshots = []
  for path in shared_dir.glob("theme.css.bak-*"):
    suffix = path.name.rsplit("-", 1)[-1]
    if suffix.isdigit() and path.is_file():
      snapshots.append((int(suffix), path))
  snapshots.sort(reverse=True)
  for _, path in snapshots[THEME_SNAPSHOT_KEEP:]:
    try:
      path.unlink()
    except OSError:
      pass


# Held by every writer of theme.css, so the light/dark switch's
# read-rewrite-write (`set_theme_mode`) never interleaves with another save
# and silently drops it.
THEME_CSS_LOCK = threading.Lock()


def _write_theme_css(data_dir: str, css: str | bytes) -> None:
  """Snapshot the prior theme.css, then write `css` atomically.  The caller
  holds `THEME_CSS_LOCK`.  The snapshot is best-effort: a snapshot failure
  must not block the write (/data git still holds the old file)."""
  from app.storage_io import atomic_write

  try:
    snapshot_theme_if_present(data_dir)
  except OSError as exc:
    _log.warning("theme.css snapshot failed: %s", exc)
  atomic_write(Path(data_dir) / "shared" / "theme.css", css)


def save_theme_css(data_dir: str, css: str | bytes) -> None:
  """Replace theme.css with `css`, keeping a snapshot of the prior file."""
  with THEME_CSS_LOCK:
    _write_theme_css(data_dir, css)


def migrate_theme_surface2_token(data_dir: str) -> bool:
  """One-time, idempotent in-place rewrite of a saved theme.css's legacy
  --surface2 token to the standard --surface-2.

  The secondary-surface token was renamed --surface2 -> --surface-2 with no
  compatibility alias, so a theme.css saved before the rename would keep the
  owner's custom value under a name the shell no longer reads. Boot runs this
  before anything is served (see startup.py), so the owner's value survives.

  Reads theme.css, rewrites the token word-boundary-safely
  (`_LEGACY_SURFACE2_RE`), and — only when something
  actually changed — snapshots the prior file first (the same recovery trail
  every theme.css write keeps) and writes the result atomically. Returns True
  when it rewrote the file, False when there was nothing to do: missing file,
  empty file, or already migrated. Every other byte is preserved, and it is
  safe to run repeatedly.
  """
  path = Path(data_dir) / "shared" / "theme.css"
  with THEME_CSS_LOCK:
    try:
      # newline="" keeps CRLF (or lone CR) endings intact: universal-newline
      # translation would read every one as LF and the atomic write would then
      # change line endings the rename never meant to touch (the same contract
      # migrate_retired_default_palette keeps).
      with open(path, encoding="utf-8", newline="") as f:
        content = f.read()
    except (OSError, UnicodeDecodeError):
      # Missing file (fresh install using DEFAULT_THEME) or unreadable — nothing
      # to migrate. Never a hard failure: the served theme is already canonical.
      return False
    migrated = _LEGACY_SURFACE2_RE.sub("--surface-2", content)
    if migrated == content:
      return False
    _write_theme_css(data_dir, migrated)
    return True


# Shipped default colours that later defaults replaced. A toggle or save writes
# the actual colours into theme.css, so an install that ever switched mode
# keeps these values instead of following the new defaults. Each entry is the
# complete identifying set (an owner who changed any of them chose their own
# palette) and the values it moves to.
_RETIRED_PAGE_PALETTES = (
  # 2026-11: a true black dark page.
  ({"--bg": "#0d0d0d", "--surface": "#171717", "--surface-2": "#212121"},
   {"--bg": "#000000"}),
  # 2026-11: a white light page with faint warm-grey cards.
  ({"--bg": "#f0eeeb", "--surface": "#ffffff", "--surface-2": "#e8e6e2"},
   {"--bg": "#ffffff", "--surface": "#f6f5f3"}),
  # 2026-12: brighten saved default dark text, but leave custom page palettes
  # alone. Earlier page migrations run first, so their old dark page matches.
  ({"--bg": "#000000", "--surface": "#171717", "--surface-2": "#212121",
    "--text": "#ececec"}, {"--text": "#f5f5f5"}),
)


_HEX_VALUE_RE = re.compile(r"#[0-9a-fA-F]{3,8}")


def _hex_value_span(css: str, node: "_CssNode") -> tuple[int, int] | None:
  """The source span of declaration `node`'s hex colour value, when the value
  is one whole hex literal and nothing else. Read from the lexer mask so a
  colon, `#` or hex sequence inside a comment, string or url() is never
  matched, and found even when the declaration is the rule's last and carries
  no trailing `;`.

  Returns None unless the entire value -- the text between the `:` and the
  declaration's terminator, with surrounding whitespace dropped -- is a single
  hex token. A value a comment or whitespace splits (`#0d0/* */d0d`) is NOT
  joined into one colour and part-rewritten: it is ambiguous, so the span is
  withheld and the file is left byte-for-byte alone."""
  _text, mask, _ok = _lex_theme_css(css[node.start:node.end])
  colon = mask.find(":")
  if colon < 0:
    return None
  value = mask[colon + 1:]
  # The only literal `;` left in the mask is the terminator -- a `;` in a
  # string or url() is neutralised and one in a comment is blanked -- but a
  # rule's last declaration may end at the `}` with no `;` at all.
  semi = value.rfind(";")
  core = value if semi < 0 else value[:semi]
  token = core.strip(_CSS_WS)
  if not _HEX_VALUE_RE.fullmatch(token):
    return None
  lead = len(core) - len(core.lstrip(_CSS_WS))
  start = node.start + colon + 1 + lead
  return start, start + len(token)


def _head_is_escaped_custom(head: str) -> bool:
  """True when a declaration's NAME -- everything before its `:` separator --
  carries a CSS escape.

  An escape can spell a custom property name without the parser's plain-name
  regex ever recognising it, and NOT only via `--b\\67`: the two leading
  hyphens can themselves be escaped (`\\2d-bg`, `-\\2d bg` both mean `--bg`),
  so the name need not literally start with `--`. Rather than decode the
  escape -- which would be an incomplete CSS parser -- any escape in the name
  is taken as "this could be another spelling of a retired base", so the
  uniqueness counts cannot be trusted.

  Only the name is inspected. The first `:` ends it; a head with no `:` is not
  a declaration (an `@import`/`@charset` statement), and an escape in the
  value or a comment is never scanned.

  The head is checked whatever node shape the parser gave it: an escaped name
  whose value starts with `{` (`--te\\78 t: {a}`) does not match the plain-name
  value-brace regex, so the parser reads it as a RULE whose prelude is that
  escaped `name:`. The ambiguity is the same -- the head is still a backslash
  spelling of a custom property -- so a selector carrying a backslash before
  its colon is conservatively treated as ambiguous too, rather than decoded."""
  colon = head.find(":")
  return colon >= 0 and "\\" in head[:colon]


def _has_escaped_custom_name(nodes: "list[_CssNode]") -> bool:
  """True when any node's head -- at any depth, a declaration OR a rule's
  prelude -- carries an escape before its `:`. Decoding the escape to learn
  which property it spells would be a CSS parser; instead the migration treats
  the whole file as ambiguous -- an escaped `\\2d-bg`, `-\\2d bg` or `--b\\67`
  could be a second declaration of a `--bg` the counts show as unique -- and
  leaves it byte-for-byte alone.

  Every node's head is inspected, not only leaf declarations': an escaped name
  with a `{`-value (`--te\\78 t: {owner:yes}`) is parsed as a rule, so a
  leaf-only walk would miss that second spelling of a retired base."""
  pending = [nodes]
  while pending:
    for node in pending.pop():
      if _head_is_escaped_custom(node.head):
        return True
      if node.body is not None:
        pending.append(node.body)
  return False


def _apply_retired_palette(css: str, retired: dict[str, str], current: dict[str, str]) -> str:
  """`css` with one retired default page palette moved to the current colours,
  or `css` unchanged when the set is not a genuine default.

  The set is migrated only when the existing parser confirms every colour in
  it is a genuine shipped default: declared exactly once in the whole file,
  all in the SAME plain top-level `:root` rule, and each equal to the retired
  value. A colour declared in another rule (`.badge { --text: ... }`), inside
  a string or `content:` value, split across two `:root` rules, or declared a
  second time means the owner made that palette their own (or the match is
  ambiguous), so the file is left byte-for-byte alone. CSS the parser cannot
  follow is left alone too, as is a file that declares any custom property
  with an escaped name (`--b\\67`), whose counts cannot be trusted. Each value
  must be one whole hex literal token: a value a comment or whitespace splits
  is ambiguous and skipped. Only the matched declarations' value bytes are
  rewritten; every other byte is preserved.
  """
  nodes, exact = _parse_css(css)
  if not exact or _has_escaped_custom_name(nodes):
    return css
  counts: dict[str, int] = {}
  for name, _value, _node in _all_custom_declarations(nodes):
    counts[name] = counts.get(name, 0) + 1
  # Each retired name's single declaration found inside a plain :root rule.
  in_root: dict[str, tuple[_CssNode, _CssNode]] = {}
  for node in nodes:
    if _is_root_rule(node):
      for name, _value, decl_node in _custom_declarations(node.body):
        if name in retired:
          in_root.setdefault(name, (node, decl_node))
  spans: dict[str, tuple[int, int]] = {}
  rule_ids: set[int] = set()
  for name, expected in retired.items():
    occurrence = in_root.get(name)
    decl = _declaration(occurrence[1]) if occurrence else None
    span = _hex_value_span(css, occurrence[1]) if occurrence else None
    if (counts.get(name, 0) != 1 or occurrence is None or decl is None
        or span is None
        or _normalized_color(decl[1]) != _normalized_color(expected)):
      return css
    spans[name] = span
    rule_ids.add(id(occurrence[0]))
  if len(rule_ids) != 1:
    return css  # the defaults must live together in one plain :root rule
  edits = sorted((spans[name][0], spans[name][1], value)
                 for name, value in current.items())
  out, prev = [], 0
  for start, end, value in edits:
    out.append(css[prev:start])
    out.append(value)
    prev = end
  out.append(css[prev:])
  return "".join(out)


def migrate_retired_default_palette(data_dir: str) -> bool:
  """Move a saved theme.css that still carries retired default colours to the
  current ones, once and in place.

  Each retired set is checked on its own (page palette, including text for the
  dark text update) with the CSS parser (`_apply_retired_palette`): a set is
  rewritten only when every colour in it is a genuine default -- declared once
  in the whole file, together in the same plain top-level `:root` rule, and
  equal to the retired value. A declaration in another rule, a string or
  `content:` value, or a second declaration means the owner chose that colour,
  and it is left alone. Every matching set moves in the same pass (later sets
  see earlier rewrites, so the dark-text set matches after the page set moves
  --bg), so one boot is enough. An owner who deliberately re-enters a complete
  retired set would see it moved again on the next boot, which is accepted as
  vanishingly rare. Like `migrate_theme_surface2_token`, it snapshots the prior
  file before one atomic write, preserves every other byte, and returns True
  only when it changed the file.
  """
  path = Path(data_dir) / "shared" / "theme.css"
  with THEME_CSS_LOCK:
    try:
      # newline="" keeps CRLF (or lone CR) line endings intact: universal
      # newline translation would rewrite every one to LF and the atomic
      # write would then change bytes the owner never touched.
      with open(path, encoding="utf-8", newline="") as f:
        content = f.read()
    except (OSError, UnicodeDecodeError):
      return False
    migrated = content
    for retired, current in _RETIRED_PAGE_PALETTES:
      migrated = _apply_retired_palette(migrated, retired, current)
    if migrated == content:
      return False
    _write_theme_css(data_dir, migrated)
    return True


def reset_theme_override(data_dir: str) -> dict:
  """Moves /data/shared/theme.css aside so DEFAULT_THEME paints again.

  The override is preserved as `theme.css.reset-bak-<unix-ts>` so
  the user can recover their previous theme if the reset was a
  mistake. Idempotent — calling with no override present is a
  no-op that reports `reset=False`.

  Returns a dict shaped like the /api/theme/reset response:
    {"reset": True,  "backup": "<absolute path>"} on success
    {"reset": False, "reason": "no override"}   when no theme.css exists
  """
  src = Path(data_dir) / "shared" / "theme.css"
  with THEME_CSS_LOCK:
    if not src.exists():
      return {"reset": False, "reason": "no override"}
    dst = src.with_name(f"theme.css.reset-bak-{int(time.time())}")
    src.rename(dst)
  return {"reset": True, "backup": str(dst)}


# =============================================================
# GENERATED DEFAULTS (debugger pointer)
# =============================================================
# `get_theme_css` serves the owner's theme.css with a generated block of
# EVERY core variable in the weakest cascade layer, `mobius-defaults` (see
# `_ensure_core_vars` for the exact layout and guarantee), so
# `GET /api/theme`, the app-frame iframe and the shell's theme-as-data slot
# always see a complete theme while owner declarations still win.  If
# theme.css on disk defines only --bg/--text yet the shell renders surfaces,
# accents and roles, that block supplied them.  Read the storage file for the
# owner's source, and `GET /api/theme` for what the browser received.

# Light-mode defaults for the structural + status vars whose correct
# value DEPENDS on mode. DEFAULT_THEME is the DARK palette, so defaulting a
# partial LIGHT theme.css from it gave dark surfaces/borders
# (--surface-2:#212121, --border-light:#1f1f1f) -- "dark surfaces in light
# mode". A light/dark toggle writes these bases too (`toggled_theme_css`), and
# app-frame.html's fallbacks repeat them (backend/tests/test_theme_roles.py
# enforces it). --accent,
# --accent-hover, the fills and --font/--mono are mode-agnostic, so they
# stay sourced from DEFAULT_THEME for both modes.
_LIGHT_DEFAULTS = {
  "--bg": "#ffffff",
  "--surface": "#f6f5f3",
  "--surface-2": "#e8e6e2",
  "--border": "#d4d1cc",
  "--border-light": "#e2dfdb",
  "--text": "#1c1b1a",
  "--muted": "#6b6864",
  "--accent-dim": "rgba(139, 108, 247, 0.08)",
  "--danger": "#ef4444",
  "--green": "#059669",
  "--warning": "#8f5a00",
  "--accent-text": "#6548d4",
  "--danger-text": "#b91c1c",
  "--green-text": "#046c4e",
  "--warning-text": "#8f5a00",
}


# CSS whitespace, and a CSS <number> or <percentage> written in ASCII, so
# `rgb(12px, ...)` and `rgb(1_0, ...)` are not colours and a leading BOM is not
# whitespace (Python's float() and str.strip() would accept them).
_CSS_WS = " \t\n\r\f"
_CSS_NUMBER_RE = re.compile(r"[+-]?(?:[0-9]+|[0-9]*\.[0-9]+)(?:[eE][+-]?[0-9]+)?%?")


def _parse_css_rgb(value: str) -> tuple[int, int, int] | None:
  """(r, g, b) of an OPAQUE colour literal, else None.

  Accepts #rgb, #rrggbb and rgb()/rgba() whose alpha is absent or 1.  A
  translucent colour composites over an unknown backdrop, so it is
  unsupported rather than read as its opaque channels.  Channels round half
  up, like JavaScript's Math.round (Python's round() is bankers' rounding).
  """
  text = value.strip(_CSS_WS).lower()
  m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", text)
  if m:
    digits = m.group(1)
    if len(digits) == 3:
      digits = "".join(c * 2 for c in digits)
    return tuple(int(digits[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
  m = re.fullmatch(r"rgba?\(([^)]*)\)", text)
  if m:
    # Accept both legacy comma-separated and modern space-separated syntax
    # (`rgb(255 255 255 / 50%)`); an unparseable form returns None and keeps
    # the previous fixed default rather than guessing.
    parts = [p for p in re.split(r"[, \t\n\r\f]+", m.group(1).replace("/", " ")) if p]
    if len(parts) not in (3, 4) or not all(_CSS_NUMBER_RE.fullmatch(p) for p in parts):
      return None
    if len(parts) == 4:
      alpha = float(parts[3][:-1]) / 100 if parts[3].endswith("%") else float(parts[3])
      if not alpha >= 1:
        return None
    try:
      channels = [
        _round_half_up(float(p[:-1]) * 255 / 100) if p.endswith("%") else _round_half_up(float(p))
        for p in parts[:3]
      ]
    except OverflowError:  # an infinite channel such as 1e999
      return None
    return tuple(max(0, min(255, c)) for c in channels)  # type: ignore[return-value]
  return None


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
  def channel(c: int) -> float:
    s = c / 255
    return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

  r, g, b = (channel(c) for c in rgb)
  return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrasting_accent_fg(accent: str | None) -> str | None:
  """DEFAULT_THEME's white, unless it would be illegible on `accent`.

  A fixed #ffffff is wrong for a light accent -- a theme setting
  --accent: #ffffff and omitting --accent-fg paints white on white.  White
  stays while it keeps 3:1 on the accent, the point past which deepening the
  fill would stop looking like the accent; otherwise black.  This only picks
  the label colour: small-text contrast comes from pairing it with
  --accent-fill, which `theme_role_vars` deepens until the label reaches
  4.5:1, so the brand purple keeps white labels on a slightly deeper fill.
  Returns None when the accent cannot be parsed, leaving the existing default
  in place.
  """
  rgb = _parse_css_rgb(accent) if accent else None
  if rgb is None:
    return None
  return "#ffffff" if _rgb_contrast(_WHITE, rgb) >= 3.0 else "#000000"


# =============================================================
# TEXT- AND FILL-SAFE COLOUR ROLES
# =============================================================
# --accent, --danger and --green serve as dots, borders and washes, where
# 3:1 is enough, but small text on a surface and labels on a button fill
# need 4.5:1.  Each base therefore has a text role and (except --warning,
# which is itself text-safe) a derived fill role.  --warning-fill is a fixed
# default instead, not derived from --warning (see DEFAULT_THEME).  Because
# light --warning is darkened to read as text, everything warning-coloured that
# is not text (a wash, border, bar, dot or diamond) paints with --warning-fill,
# the same amber in both modes, and text keeps --warning-text.  The
# shipped values live in
# DEFAULT_THEME / _LIGHT_DEFAULTS; `theme_role_vars` fills in roles a theme
# omitted, deriving them from the theme's own base when it is custom.
# The case tables backend/tests/theme_role_cases.json (flat declarations) and
# frontend/src/lib/__tests__/themeCssCases.json (whole stylesheets, also the
# served CSS the shell's applier tests paint) pin the results.
_ROLE_SOURCES = (
  {"base": "--accent", "text": "--accent-text", "fill": "--accent-fill",
   "fill_hover": "--accent-fill-hover"},
  {"base": "--danger", "text": "--danger-text", "fill": "--danger-fill"},
  {"base": "--green", "text": "--green-text", "fill": "--green-fill"},
  {"base": "--warning", "text": "--warning-text"},
)
_ROLE_KEYS = frozenset(
  role for source in _ROLE_SOURCES for key, role in source.items() if key != "base"
)
_MIN_TEXT_CONTRAST = 4.5
_WHITE = (255, 255, 255)
_BLACK = (0, 0, 0)

# Comment above the generated defaults block `_ensure_core_vars` places
# before the owner's CSS.  `_GENERATED_BLOCK_RE` finds that block by this
# exact text, so a toggle never persists it as owner CSS.
INJECTED_DEFAULTS_MARKER = "Möbius: injected defaults for variables the theme omitted"
# The cascade layer holding every generated default.  It is declared before
# any owner layer, so it is the weakest layer: owner rules in any layer, and
# unlayered owner rules, beat it.  app-frame.html's static fallbacks and the
# shell's index.css typography defaults use the same layer.
DEFAULTS_LAYER = "mobius-defaults"
# A generated block in the current layered form or either older form (the
# leading `:where(:root)` and the trailing `:root`), plus the layer-order
# statement, so a stale copy is dropped and regenerated.
# The current form is matched byte-exactly so regenerating is idempotent.
_GENERATED_BLOCK_RE = re.compile(
  r"/\* " + re.escape(INJECTED_DEFAULTS_MARKER) + r" \*/\n@layer " + DEFAULTS_LAYER
  + r" \{\n:where\(:root\) \{\n[^}]*\}\n\}\n"
  + r"|@layer " + DEFAULTS_LAYER + r";\n"
  + r"|/\*\s*" + re.escape(INJECTED_DEFAULTS_MARKER)
  + r"\s*\*/\s*(?::where\(:root\)|:root)\s*\{[^}]*\}\s*"
)
_SURFACE_KEYS = ("--bg", "--surface", "--surface-2")


def _rgb_contrast(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
  la, lb = _relative_luminance(a), _relative_luminance(b)
  return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _to_hex(rgb) -> str:
  return "#" + "".join(f"{c:02x}" for c in rgb)


def _round_half_up(x: float) -> int:
  # Half up; Python's round() is bankers' rounding.
  return math.floor(x + 0.5)


def _mix_toward(rgb, target, fraction: float) -> tuple[int, int, int]:
  return tuple(_round_half_up(c + (t - c) * fraction) for c, t in zip(rgb, target))  # type: ignore[return-value]


def _nearest_passing_mix(rgb, preferred, meets) -> str | None:
  """The smallest 1% sRGB mix of `rgb` toward black or white satisfying
  `meets`, trying `preferred` first and keeping it on a tie.  None when
  neither endpoint can (for example a mid-grey label): the caller must not
  present any colour as passing."""
  best: tuple[int, str] | None = None
  for target in (preferred, _WHITE if preferred == _BLACK else _BLACK):
    for i in range(101):
      if best is not None and i >= best[0]:
        break
      mixed = _mix_toward(rgb, target, i / 100)
      if meets(mixed):
        best = (i, _to_hex(mixed))
        break
  return best[1] if best else None


def _normalized_color(value: str) -> str:
  text = re.sub(r"[ \t\n\r\f]+", "", str(value).lower())
  m = re.fullmatch(r"#([0-9a-f])([0-9a-f])([0-9a-f])", text)
  return "#" + "".join(c * 2 for c in m.groups()) if m else text


def _shipped_palette(mode: str) -> dict[str, str]:
  palette = {}
  for line in DEFAULT_THEME.splitlines():
    m = re.match(r"\s*(--[\w-]+)\s*:\s*([^;]+);", line)
    if m:
      palette[m.group(1)] = m.group(2).strip()
  if mode == "light":
    palette.update(_LIGHT_DEFAULTS)
  return palette


def shipped_palettes_css() -> str:
  """Both shipped palettes, complete, as read-only reference CSS."""
  blocks = [
    f':root[data-theme="{mode}"] {{\n'
    + "".join(f"  {key}: {value};\n" for key, value in _shipped_palette(mode).items()) + "}\n"
    for mode in ("dark", "light")
  ]
  return ("/* What a theme falls back to in each mode. A theme that changes a base\n"
          "   colour gets its text and fill roles derived from that colour. */\n" + "\n".join(blocks))


def _is_shipped_value(key: str, value: str) -> bool:
  v = _normalized_color(value)
  return any(
    key in palette and _normalized_color(palette[key]) == v
    for palette in (_shipped_palette("dark"), _shipped_palette("light"))
  )


def theme_role_vars(
  declared: dict[str, str], mode: str, unfollowed: "frozenset[str] | set[str]" = frozenset(),
  unfollowed_accent: str | None = None,
) -> dict[str, str]:
  """Every role token, plus --accent-fg, for a theme whose plain-:root
  custom properties are `declared`.  `unfollowed` names the custom
  properties the theme also declares somewhere else (another selector, a
  condition, a layer, nested), where its value cannot be known here;
  `unfollowed_accent` is the owner's accent found there, which picks the
  --accent-fg label for the `var(--accent)` fill.

  - A base in `unfollowed` gets `var(<base>)` for its roles, the pre-role
    behaviour: buttons and links follow whatever the theme's own base
    resolves to rather than a colour derived from another value.
  - A shipped base (of either mode) gets the shipped role when that meets
    its target on this theme's surfaces / label.
  - Otherwise the role is the nearest black/white mix of the theme's base
    that meets 4.5:1.  Guaranteed only for opaque hex/rgb() literals: a
    translucent or other colour syntax, or a target no mix can reach, gets
    `var(<base>)` -- passed through, not certified.
  - A label or fill the theme declared is used as the input for the fills
    and hover that pair with it.

  Every value is a hex colour or a `var()` of a core variable: the owner's
  text never enters the generated block.

  These are DEFAULTS: they sit in the leading generated block, so any role
  the owner declares anywhere outranks them by ordinary cascade.
  """
  palette = _shipped_palette(mode)

  def value(key: str) -> str:
    return declared.get(key, palette.get(key, ""))

  surfaces = [_parse_css_rgb(value(k)) or _parse_css_rgb(palette[k]) for k in _SURFACE_KEYS]
  light_surfaces = _relative_luminance(surfaces[0]) > 0.179

  label_on = unfollowed_accent if "--accent" in unfollowed and unfollowed_accent else value("--accent")
  out: dict[str, str] = {"--accent-fg": _contrasting_accent_fg(label_on) or "#ffffff"}
  fg_rgb = _parse_css_rgb(declared.get("--accent-fg", out["--accent-fg"]))

  def reads_on_surfaces(rgb) -> bool:
    return all(_rgb_contrast(rgb, s) >= _MIN_TEXT_CONTRAST for s in surfaces)

  def carries_fg(rgb) -> bool:
    return fg_rgb is not None and _rgb_contrast(fg_rgb, rgb) >= _MIN_TEXT_CONTRAST

  def away_from_fg(rgb):
    # Prefer moving away from the label: deeper under a light label, lighter under a dark one.
    if fg_rgb is not None and _relative_luminance(fg_rgb) < _relative_luminance(rgb):
      return _WHITE
    return _BLACK

  for source in _ROLE_SOURCES:
    base = value(source["base"])
    unknown = source["base"] in unfollowed
    base_rgb = None if unknown else _parse_css_rgb(base)
    shipped_base = not unknown and _is_shipped_value(source["base"], base)

    def pick(role, meets, preferred):
      if shipped_base and meets(_parse_css_rgb(palette[role])):
        return palette[role]
      derived = _nearest_passing_mix(base_rgb, preferred(base_rgb), meets) if base_rgb else None
      return derived or f"var({source['base']})"

    toward = _BLACK if light_surfaces else _WHITE
    out[source["text"]] = pick(source["text"], reads_on_surfaces, lambda _rgb: toward)
    fill = source.get("fill")
    if fill:
      out[fill] = pick(fill, carries_fg, away_from_fg)
    hover = source.get("fill_hover")
    if hover:
      fill_rgb = _parse_css_rgb(declared.get(fill, out[fill]))
      out[hover] = (_to_hex(_mix_toward(fill_rgb, away_from_fg(fill_rgb), 0.1)) if fill_rgb
                    else "var(--accent-hover)")
  return out


_DECLARATION_RE = re.compile(r"(--[\w-]+|-?[A-Za-z_][\w-]*)[ \t\n\r\f]*:(.*)", re.S)
_CUSTOM_VALUE_HEAD_RE = re.compile(r"--[\w-]+[ \t\n\r\f]*:")
_IMPORTANT_RE = re.compile(r"![ \t\n\r\f]*important$", re.I)
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _is_ident_byte(c: str) -> bool:
  """True for a CSS identifier code point: an ASCII letter or digit, `_`, `-`,
  or any non-ASCII character. A digit cannot START an identifier, but it can
  continue one, and recognising it here only ever extends a token the lexer is
  already reading, so it never mis-splits one."""
  return ("a" <= c <= "z" or "A" <= c <= "Z" or "0" <= c <= "9"
          or c in "_-" or ord(c) >= 0x80)


def _consume_escape(css: str, i: int, n: int) -> tuple[int, str] | None:
  """`css[i]` is a backslash. Returns (end, decoded char) of the CSS escape it
  begins, or None when it is not a valid escape (a trailing backslash, or a
  backslash before LF, CR or form feed). A hex escape is 1-6 hex digits with ONE optional
  trailing whitespace consumed (a CRLF counts as that one); any other
  non-newline character is an identity escape of itself. The decoded character
  is only ever compared case-insensitively to `url`, so an out-of-range or
  surrogate code point collapses to U+FFFD rather than raising."""
  if i + 1 >= n or css[i + 1] in "\n\r\f":
    return None
  nxt = css[i + 1]
  if nxt in _HEX_DIGITS:
    k = i + 1
    while k < n and k - (i + 1) < 6 and css[k] in _HEX_DIGITS:
      k += 1
    j = k
    if j < n:
      if css[j] == "\r" and j + 1 < n and css[j + 1] == "\n":
        j += 2
      elif css[j] in _CSS_WS:
        j += 1
    cp = int(css[i + 1:k], 16)
    valid = 0 < cp <= 0x10FFFF and not 0xD800 <= cp <= 0xDFFF
    return j, (chr(cp) if valid else "�")
  return i + 2, nxt


def _consume_ident(css: str, i: int, n: int) -> tuple[int, str] | None:
  """Consume the CSS identifier (ident code points and escapes) at `css[i]`,
  returning (end, decoded identifier) or None when none begins there. Decoding
  the escapes is what lets `url` be recognised by its WHOLE name regardless of
  spelling -- `\\75 rl`, `--asset\\2d url` -- at the point CSS itself decides a
  token's identity, instead of matching the literal bytes `url`."""
  j = i
  decoded: list[str] = []
  while j < n:
    c = css[j]
    if c == "\\":
      esc = _consume_escape(css, j, n)
      if esc is None:
        break
      j, char = esc
      decoded.append(char)
    elif _is_ident_byte(c):
      decoded.append(c)
      j += 1
    else:
      break
  return (j, "".join(decoded)) if j > i else None


def _emit_ident(text: list[str], mask: list[str], css: str, i: int, end: int) -> None:
  """Append the identifier `css[i:end]` to the lexer streams: its bytes verbatim
  in the text, and in the mask with every escape sequence neutralised to `x`.
  An escape can spell a structural byte (`\\7b` is `{`, `\\28` is `(`), so its
  raw bytes must never read as structure."""
  j = i
  while j < end:
    if css[j] == "\\":
      esc = _consume_escape(css, j, end)
      stop = esc[0] if esc else j + 1
      text.append(css[j:stop])
      mask.append("x" * (stop - j))
      j = stop
    else:
      text.append(css[j])
      mask.append(css[j])
      j += 1


def _is_url_non_printable(c: str) -> bool:
  """A non-printable code point the CSS url-token grammar forbids unquoted
  (U+0000-0008, U+000B, U+000E-001F, U+007F); its presence makes a bad-url."""
  o = ord(c)
  return o <= 0x08 or o == 0x0B or 0x0E <= o <= 0x1F or o == 0x7F


def _scan_unquoted_url(css: str, i: int, n: int) -> tuple[int, bool]:
  """Scan the contents of an UNQUOTED url() from `i` (the first byte after the
  `(` and its optional leading whitespace). Returns (end, ok): `end` is the
  index of the closing `)` (or `n` when unclosed), and `ok` is False for a
  CSS bad-url -- one left unclosed, or whose contents hold a `"`, `'`, `(`,
  interior whitespace followed by more content, an invalid escape, or a
  non-printable byte. A bad-url is still consumed to its `)` so the brace
  balance is unchanged, but `ok` tells the parser the file is malformed, so
  the migration and toggle leave it alone rather than rewrite broken input."""
  j = i
  ok = True
  while j < n and css[j] != ")":
    c = css[j]
    if c == "\\":
      esc = _consume_escape(css, j, n)
      if esc is None:  # a `\` before a newline/EOF is not a valid escape
        ok = False
        j += 1
      else:
        j = esc[0]
    elif c in "\"'(":
      ok = False
      j += 1
    elif c in _CSS_WS:
      while j < n and css[j] in _CSS_WS:
        j += 1
      if j < n and css[j] != ")":  # whitespace is only allowed as trailing
        ok = False
    elif _is_url_non_printable(c):
      ok = False
      j += 1
    else:
      j += 1
  return (n, False) if j >= n else (j, ok)


def _lex_theme_css(css: str) -> tuple[str, str, bool]:
  """The comment-blanked text plus a same-length mask in which string and
  unquoted url() contents and escaped characters are neutralised, so
  structure is read from the mask while values are sliced from the text.
  The bool is False for syntax the lexer cannot follow (an unterminated
  string, comment or url)."""
  text: list[str] = []
  mask: list[str] = []
  ok = True
  i, n = 0, len(css)
  while i < n:
    ch = css[i]
    if i == 0 and ch == "\ufeff":
      # CSS treats only a file-leading UTF-8 BOM as a signature. Mask it as
      # one space, not by slicing it away: node spans must still index the
      # original source for byte-exact value edits. Interior FEFF is not a
      # signature and must remain part of the parsed selector/value.
      text.append(" ")
      mask.append(" ")
      i += 1
    elif ch == "/" and css[i + 1:i + 2] == "*":
      j = css.find("*/", i + 2)
      if j < 0:
        ok, j = False, n
      else:
        j += 2
      text.append(" " * (j - i))
      mask.append(" " * (j - i))
      i = j
    elif ch in "\"'":
      text.append(ch)
      mask.append(ch)
      i += 1
      closed = False
      while i < n:
        c = css[i]
        if c == "\\":
          # A string's escaped newline is a continuation. CSS treats CRLF as
          # one newline, so consume both bytes; leaving its LF behind would
          # incorrectly mark this otherwise valid string as unterminated.
          end = min(i + 2, n)
          if css[i + 1:i + 2] == "\r" and css[i + 2:i + 3] == "\n":
            end += 1
          text.append(css[i:end])
          mask.append("x" * (end - i))
          i = end
        elif c == ch:
          text.append(c)
          mask.append(c)
          i += 1
          closed = True
          break
        elif c in "\n\r\f":
          break
        else:
          text.append(c)
          mask.append("x")
          i += 1
      if not closed:
        ok = False
    elif ch in "#@":
      # A hash-token (`#name`) or at-keyword (`@name`) consumes its trailing
      # identifier, so a `url` spelled inside it (`#url(`, `@url(`) belongs to
      # THAT token and the following `(` is an ordinary block, never a url()
      # token. `@import url(...)` is unaffected: the at-keyword ends at the
      # whitespace, so the later standalone `url(` is still a url() token.
      text.append(ch)
      mask.append(ch)
      i += 1
      consumed = _consume_ident(css, i, n)
      if consumed is not None:
        _emit_ident(text, mask, css, i, consumed[0])
        i = consumed[0]
    elif _is_ident_byte(ch) or ch == "\\":
      # Consume a whole identifier (with escapes) and decide its identity the
      # way CSS does: a url() token begins only when the DECODED name is `url`
      # and `(` follows, so `--asset-url(`, `--asset\2d url(` and `\75 rl(` are
      # resolved by their full name, not the literal bytes `url`.
      consumed = _consume_ident(css, i, n)
      if consumed is None:
        # A lone backslash that begins no valid escape (trailing, or before a
        # newline): neutralise just it, so a following byte still reads normally.
        text.append(ch)
        mask.append("x")
        i += 1
        continue
      end, name = consumed
      if name.lower() == "url" and end < n and css[end] == "(":
        # Skip the optional whitespace CSS allows after `url(`; it stays literal
        # in the mask as part of the token's structural `(`.
        k = end + 1
        while k < n and css[k] in _CSS_WS:
          k += 1
        if k >= n or css[k] in "\"'":
          # A quoted `url("...")` is an ordinary function whose string the next
          # pass neutralises; emit the name and `(` and let it run.
          _emit_ident(text, mask, css, i, end)
          text.append("(")
          mask.append("(")
          i = end + 1
        else:
          # An unquoted url() ends at its first `)`: its `;`/`]` must never
          # read as structure. `_scan_unquoted_url` also reports a CSS bad-url
          # (an unclosed url, or one holding `"`, `'`, `(`, interior
          # whitespace or a non-printable byte), so malformed input makes the
          # parse inexact and the migration/toggle leave it alone.
          j, url_ok = _scan_unquoted_url(css, k, n)
          if not url_ok:
            ok = False
          _emit_ident(text, mask, css, i, end)
          text.append(css[end:j])
          mask.append(css[end:k] + "x" * (j - k))
          i = j
      else:
        _emit_ident(text, mask, css, i, end)
        i = end
    else:
      text.append(ch)
      mask.append(ch)
      i += 1
  return "".join(text), "".join(mask), ok



class _CssNode(NamedTuple):
  """One statement, declaration or `{}` rule.  `head` is its text before the
  `;` or `{` with comments blanked and whitespace stripped; [start, end) is
  its span in the source, from the head's first character to just past its
  `;` or `}` (a rule's last declaration may end at the rule's `}`); `body`
  holds a rule's children and is None otherwise."""

  head: str
  start: int
  end: int
  body: "list[_CssNode] | None"


def _parse_css(css: str) -> tuple[list["_CssNode"], bool]:
  """The top-level nodes of `css`, read from the lexer's mask so a `;`, `{`
  or `}` inside a comment, string or url() is never structure, plus whether
  the parse is exact.  It is not when the lexer cannot follow the CSS or the
  braces do not balance; the nodes are then a best effort (an unclosed rule
  is dropped, a stray `}` ends a node of its own), which only the
  leading-statement reader relies on.  Text after the last `;` or `}` at a
  level is not a node.  A `{}` block in a custom property's value
  (`--x: {a: b};`) belongs to that declaration, not a nested rule.  A `;`,
  `{`, `}`, `)` or `]` inside a value's `()`, `[]` or `{}` -- a function,
  attribute or block value such as `--x: color-mix(in srgb, red; blue)` or
  `--x: fn({a; b})` -- is part of that value, never a declaration terminator
  or nested rule.  All three bracket kinds are tracked on ONE matched stack
  (ordinary stylesheet rule braces stay structural), so a `{` opened inside
  `()` must close before that `)`: a closer that does not match the innermost
  opener, a stray closer, or any bracket left open makes the parse inexact
  (like an unclosed brace), so ambiguous input is skipped, not part-rewritten."""
  text, mask, ok = _lex_theme_css(css)
  levels: list[list[_CssNode]] = [[]]
  opened: list[tuple[str, int]] = []
  segment = 0
  # Expected closers for the value delimiters currently open -- (), [] and a
  # `{}` block in a custom property's value -- as one stack, so the kinds
  # cannot desync (a `)` cannot close while a `{` is still open inside it).
  value: list[str] = []
  _closer = {"(": ")", "[": "]", "{": "}"}

  def head_at(end: int) -> tuple[str, int]:
    raw = text[segment:end]
    head = raw.strip(_CSS_WS)
    return head, segment + len(raw) - len(raw.lstrip(_CSS_WS))

  for i, ch in enumerate(mask):
    if value:
      if ch in "([{":
        value.append(_closer[ch])
      elif ch in ")]}":
        if ch == value[-1]:
          value.pop()
        else:
          ok = False  # mismatched closer: keep suppressing, but refuse the file
      continue
    if ch in "([":
      value.append(_closer[ch])
      continue
    if ch in ")]":
      ok = False  # stray closer with no matching opener
      continue
    if ch == "{" and _CUSTOM_VALUE_HEAD_RE.match(head_at(i)[0]):
      value.append("}")
      continue
    if ch == "{":
      opened.append(head_at(i))
      levels.append([])
    elif ch == "}":
      if not opened:
        ok = False
        head, start = head_at(i + 1)
        levels[-1].append(_CssNode(head, start, i + 1, None))
        segment = i + 1
        continue
      head, start = head_at(i)
      if head:
        levels[-1].append(_CssNode(head, start, i, None))
      body = levels.pop()
      head, start = opened.pop()
      levels[-1].append(_CssNode(head, start, i + 1, body))
    elif ch == ";":
      head, start = head_at(i)
      if head:
        levels[-1].append(_CssNode(head, start, i + 1, None))
    else:
      continue
    segment = i + 1
  return levels[0], ok and not opened and not value


def _declaration(node: "_CssNode") -> tuple[str, str] | None:
  """(name, value) when `node` is a declaration, else None."""
  m = _DECLARATION_RE.fullmatch(node.head) if node.body is None else None
  return (m.group(1), m.group(2).strip(_CSS_WS)) if m else None


def _custom_declarations(nodes: "list[_CssNode]") -> "list[tuple[str, str, _CssNode]]":
  """(name, value, node) of each custom property among `nodes`, in order."""
  return [(*decl, node) for node in nodes
          if (decl := _declaration(node)) and decl[0].startswith("--")]


def _all_custom_declarations(nodes: "list[_CssNode]") -> "list[tuple[str, str, _CssNode]]":
  """(name, value, node) of every custom property among `nodes` at any depth
  (walked without recursion, so no nesting depth can overflow the stack)."""
  out: list[tuple[str, str, _CssNode]] = []
  pending = [nodes]
  while pending:
    level = pending.pop()
    out += _custom_declarations(level)
    pending += [node.body for node in level if node.body is not None]
  return out


def _winners(declarations: "list[tuple[str, str, _CssNode]]") -> dict[str, int]:
  """The index of the declaration each name resolves to: the last, except
  that an !important one beats later normal ones."""
  out: dict[str, int] = {}
  for i, (name, value, _node) in enumerate(declarations):
    if not (name in out and _IMPORTANT_RE.search(declarations[out[name]][1])
            and not _IMPORTANT_RE.search(value)):
      out[name] = i
  return out


def _is_root_rule(node: "_CssNode") -> bool:
  return node.body is not None and node.head == ":root"


def _custom_names(nodes: "list[_CssNode]") -> set[str]:
  """Every custom property declared among `nodes`, at any depth (walked
  without recursion, so no nesting depth can overflow the stack)."""
  names: set[str] = set()
  pending = [nodes]
  while pending:
    level = pending.pop()
    names.update(name for name, _value, _node in _custom_declarations(level))
    pending += [node.body for node in level if node.body is not None]
  return names


def _scan_theme_css(css: str) -> tuple[dict[str, str], set[str]] | None:
  """(the winning custom properties of the theme's unconditional top-level
  `:root { }` rules, the names of custom properties it declares anywhere
  else), or None when the CSS uses syntax the parser cannot follow.

  In the plain roots the last declaration wins and an !important one beats
  later normal ones.  "Anywhere else" is every other rule, condition, layer
  or nesting level, whose value at the root this scanner does not resolve.
  A generated block is ignored.
  """
  # A generated prefix is removed for ownership, but still occupies a CSS
  # boundary: an FEFF following it must not become a byte-zero signature.
  nodes, exact = _parse_css(_GENERATED_BLOCK_RE.sub(" ", css or ""))
  return _scan_nodes(nodes) if exact else None


def _scan_nodes(nodes: "list[_CssNode]") -> tuple[dict[str, str], set[str]]:
  in_root: list[tuple[str, str, _CssNode]] = []
  elsewhere: set[str] = set()
  for node in nodes:
    if _is_root_rule(node):
      in_root += _custom_declarations(node.body)
      elsewhere |= _custom_names([child for child in node.body if child.body is not None])
    else:
      elsewhere |= _custom_names([node])
  root = {name: _IMPORTANT_RE.sub("", in_root[i][1]).strip(_CSS_WS)
          for name, i in _winners(in_root).items()}
  return root, elsewhere


def scan_root_declarations(css: str) -> dict[str, str] | None:
  """The winning custom properties of the theme's plain top-level `:root`
  rules (see `_scan_theme_css`), or None when the CSS cannot be followed.
  These values only feed role derivation and mode inference; they never
  decide what is emitted."""
  scan = _scan_theme_css(css)
  return scan[0] if scan else None


def _first_hex_anywhere(css: str, name: str) -> str | None:
  """The first hex value declared for custom property `name` anywhere in
  `css` -- any rule, condition, layer or nesting -- outside comments,
  strings and url(), or None.  The fallback for a value the plain-:root
  scan cannot resolve; it reads even CSS the scanner cannot follow."""
  _text, mask, _ok = _lex_theme_css(_GENERATED_BLOCK_RE.sub(" ", css or ""))
  m = re.search(r"(?<![A-Za-z0-9_-])" + re.escape(name)
                + r"[ \t\n\r\f]*:[ \t\n\r\f]*(#[0-9a-fA-F]{3,8})(?![0-9A-Za-z_-])", mask)
  return m.group(1) if m else None


def _owner_hex_bg(css: str) -> str | None:
  """The owner's winning plain-:root --bg when it is a hex colour, else the
  first hex --bg declared anywhere (an `html` rule, a condition, a layer)."""
  bg = (scan_root_declarations(css) or {}).get("--bg", "")
  return bg if re.fullmatch(r"#[0-9a-fA-F]{3,8}", bg) else _first_hex_anywhere(css, "--bg")


def _infer_theme_mode(css: str) -> str:
  """'light' or 'dark' from the owner's hex --bg (`_owner_hex_bg`).  With
  no hex --bg at all it is 'dark', the historical default (DEFAULT_THEME is
  dark).  #RGB/#RGBA double their nibbles and #RRGGBB/#RRGGBBAA use their
  leading six digits: alpha never changes the dark-vs-light direction.
  """
  m = re.fullmatch(r"#([0-9a-fA-F]{3,8})", _owner_hex_bg(css) or "")
  if not m or len(m.group(1)) not in (3, 4, 6, 8):
    return "dark"
  raw = m.group(1)
  raw = "".join(c * 2 for c in raw[:3]) if len(raw) <= 4 else raw[:6]
  r, g, b = (int(raw[i:i + 2], 16) for i in (0, 2, 4))
  return "dark" if (r + g + b) / 3 < 128 else "light"


def theme_defaults_for_css(css: str) -> dict[str, str]:
  """Every core variable's default for `css`: the shipped palette of its
  inferred mode, with roles derived from its winning plain-:root bases (or
  from the shipped bases).  A base the theme also declares where the
  scanner cannot resolve it -- or any base, when the scanner cannot follow
  the CSS at all -- gets `var(<base>)` roles.  Its --accent-fg default
  then follows the first hex --accent declared anywhere, so the label
  stays legible on the `var(--accent)` fill."""
  mode = _infer_theme_mode(css)
  defaults = _shipped_palette(mode)
  root, elsewhere = _scan_theme_css(css) or ({}, {source["base"] for source in _ROLE_SOURCES})
  accent = _first_hex_anywhere(css, "--accent") if "--accent" in elsewhere else None
  defaults.update(theme_role_vars(root, mode, elsewhere, accent))
  return defaults


_PRELUDE_AT_RE = re.compile(r"@(charset|import|layer)\b", re.I)


def _leading_statements(nodes: "list[_CssNode]") -> "list[_CssNode]":
  """The leading @charset, @import and @layer *statements*: CSS allows only
  these before other rules, so they must stay first.  An @layer block is a
  rule and ends them."""
  out = []
  for node in nodes:
    if node.body is not None or not _PRELUDE_AT_RE.match(node.head):
      break
    out.append(node)
  return out


def _ensure_core_vars(css: str) -> str:
  """The effective theme: the owner's CSS plus one generated block of every
  core variable, held in the `mobius-defaults` cascade layer.

  Layout: a leading @charset stays first; then `@layer mobius-defaults;`
  (declaring the layer before any owner layer, so it is the weakest); then
  the owner's @import/@layer statements; then the generated
  `@layer mobius-defaults { :where(:root) { ... } }`; then the rest of the
  owner's CSS.  Insertion points are between complete statements found by
  the lexer, and the owner's bytes are not rewritten -- except that a
  generated block or layer statement from an earlier read or toggle is
  dropped and regenerated.

  Guarantee: for every core variable, any normal owner declaration that
  applies to the root element (unlayered or in any owner layer, in any
  rule or condition) takes precedence over the generated default, and a
  variable the owner never declared still resolves.  An owner !important
  declaration also wins.  A base the owner also sets outside a plain :root
  gets `var(<base>)` roles, uncertified.  Not guaranteed: that the served
  `bg` metadata matches a background set outside a plain :root -- it is a
  pre-paint hint only; the appliers read the background from the cascade.
  """
  # This is the boundary between saved stylesheet bytes and the Unicode CSS
  # inserted into a <style> element. A disk signature is never CSS content;
  # only the byte-zero FEFF is omitted, never an interior one.
  # Derive roles from the untrimmed source: stripping a genuine signature
  # before scanning would turn a second (interior) FEFF into a signature too.
  defaults = theme_defaults_for_css(_GENERATED_BLOCK_RE.sub(" ", css))
  owner = _GENERATED_BLOCK_RE.sub("", css.removeprefix("\ufeff"))
  if owner.startswith("\ufeff"):
    # Removing a disk signature or a generated prefix must not reinterpret
    # the next (interior) FEFF as another signature while finding statements.
    owner = " " + owner
  lines = "\n".join(f"  {name}: {defaults[name]};" for name in sorted(defaults))
  block = (f"/* {INJECTED_DEFAULTS_MARKER} */\n@layer {DEFAULTS_LAYER} {{\n"
           f":where(:root) {{\n{lines}\n}}\n}}\n")
  lead = _leading_statements(_parse_css(owner)[0])
  prelude_end = lead[-1].end if lead else 0
  charset_end = lead[0].end if lead and lead[0].head[:8].lower() == "@charset" else 0
  return (owner[:charset_end] + f"@layer {DEFAULTS_LAYER};\n" + owner[charset_end:prelude_end]
          + block + owner[prelude_end:])


_CUSTOM_BG_RE = re.compile(r"/\* Möbius customization \(Settings\) \*/\n[^{}]*\{[^{}]*?--bg: (#[0-9a-f]{6});")


def _theme_bg(effective_css: str) -> str:
  """A pre-paint HINT for the theme's background: the owner's hex --bg
  (`_owner_hex_bg`, as `_infer_theme_mode` reads it), else the generated
  default.  It may not be the background a condition or layer
  resolves to; that is why the appliers only use this value for chrome
  painted before the theme stylesheet applies (theme-color, the first
  frame) and read the real background from the cascade afterwards.
  A background picked in Customization (the rule `theme_custom.css_for`
  lays over the theme) wins, as it does in the cascade."""
  custom = _CUSTOM_BG_RE.search(effective_css or "")
  if custom:
    return custom.group(1)
  bg = _owner_hex_bg(effective_css)
  if bg:
    return bg
  m = re.search(r"--bg:\s*(#[0-9a-fA-F]{3,8})", effective_css)
  return m.group(1) if m else "#000000"


# =============================================================
# LIGHT/DARK TOGGLE
# =============================================================
# The Settings switch rewrites theme.css for the other mode.  The server is
# the only place that does it: `GET /api/theme` carries the result as a
# preview the shell paints on tap, and `POST /api/theme/mode` rewrites the
# file from what is on disk at that moment.

# Always take the new mode's value: a dark surface is never right in light
# mode, custom or not.
_STRUCTURAL_KEYS = frozenset(
  ("--bg", "--surface", "--surface-2", "--border", "--border-light", "--text", "--muted"),
)
_TYPOGRAPHY_KEYS = ("--font", "--mono")
# The neutral roles are expressions over the base colours, the same in both
# modes, so the generated block paints them and a toggle never writes them.
_NEUTRAL_ROLE_KEYS = frozenset((
  "--btn-fill", "--btn-fill-hover", "--btn-edge", "--sel-fill", "--hover-wash",
  "--focus-edge", "--strong-fill", "--strong-fg",
))
# The roles plus --accent-fg: painted by the generated block, never written
# back unless the owner chose a value of their own.
_DERIVED_KEYS = _ROLE_KEYS | {"--accent-fg"}


def _base_colors(mode: str) -> dict[str, str]:
  """The base colours a toggle writes for `mode`, in DEFAULT_THEME order."""
  return {
    key: value for key, value in _shipped_palette(mode).items()
    if key not in _DERIVED_KEYS and key not in _TYPOGRAPHY_KEYS and key not in _NEUTRAL_ROLE_KEYS
  }


class UnreadableThemeCss(ValueError):
  """theme.css cannot be rewritten for the other mode (`toggled_theme_css`)."""


def toggled_theme_css(css: str, old_mode: str, new_mode: str) -> str:
  """theme.css for `new_mode`, rewritten from `css`, the theme as it stands
  in `old_mode` (a previously generated block in it is ignored).

  Only the first top-level plain `:root` rule is rebuilt; every other byte
  of the owner's CSS is kept.  Inside that rule the content stays in its
  order: a mode-owned colour is swapped where it stood, a custom property
  overridden later in the rule and `color-scheme` are dropped, and
  everything else -- a repeated declaration (a fallback before a newer
  syntax), a nested rule, a line no pattern here reads -- is kept verbatim;
  only the comments between them go.  CSS the parser cannot follow (an unclosed string,
  comment or url(), or unbalanced braces) raises `UnreadableThemeCss`: its
  rules cannot be found, so no rewrite could change the colours it sets
  without stacking another rule on every switch.

  A declared colour is MODE-OWNED, and replaced by the new mode's value,
  when it is a structural key, a shipped value of either mode (the shipped
  value of one mode carried into the other by an older toggle is not an
  owner choice), or a role equal to what `old_mode` derives from the
  theme's own bases.  Every other value is the owner's and survives, so a
  custom accent outlives any number of round trips.  The one ambiguity: an
  owner who deliberately chose a shipped value of the other mode gets it
  swapped.  Roles and typography are not written unless the owner declared
  them; the generated block paints them, so a later base edit re-derives
  the roles.
  """
  # A UTF-8 signature belongs to the saved file, not to its first selector.
  # Keep it outside the rewrite: with no plain :root the rewrite inserts a
  # new rule first, and moving the signature to the old first rule would make
  # it an interior FEFF (and leave the new file without a signature).
  signature = "\ufeff" if css.startswith("\ufeff") else ""
  owner = _GENERATED_BLOCK_RE.sub("", css[len(signature):])
  if owner.startswith("\ufeff"):
    # A second FEFF after a disk signature, or one exposed by removing a
    # generated prefix, is stylesheet content in this now-unsigned string.
    owner = " " + owner
  nodes, exact = _parse_css(owner)
  if not exact:
    raise UnreadableThemeCss(
      "theme.css has an unclosed string, comment, url() or rule, so the "
      "light/dark switch cannot rewrite it. Fix the file, then switch again.")
  root, elsewhere = _scan_nodes(nodes)
  # The leading @charset/@import/@layer statements only count before every
  # rule, so they stay first, verbatim.
  lead = _leading_statements(nodes)
  prelude_end = lead[-1].end if lead else 0
  rule = next((node for node in nodes[len(lead):] if _is_root_rule(node)), None)
  # The rule is rebuilt where it stood, so the rules around it keep their
  # order of precedence; with none, the new one goes first.
  if rule:
    before, after = (owner[prelude_end:rule.start].strip(_CSS_WS),
                     owner[rule.end:].strip(_CSS_WS))
  else:
    before, after = "", owner[prelude_end:].strip(_CSS_WS)
  body = rule.body if rule else []
  custom = _custom_declarations(body)
  winners = _winners(custom)
  declared = {name: custom[i][1] for name, i in winners.items()}
  winner_at = {custom[i][2].start: name for name, i in winners.items()}

  derived = theme_role_vars({k: v for k, v in root.items() if k not in _DERIVED_KEYS}, old_mode)

  def mode_owned(key: str, value: str) -> bool:
    return (key in _STRUCTURAL_KEYS
            or (key != "--accent-fg" and _is_shipped_value(key, value))
            or (key in _DERIVED_KEYS and derived.get(key) == value))

  # The full base palette, so a token an older toggle stripped is restored. A
  # non-structural colour the theme sets in another rule (a layer, an
  # `html {}`) is left to that rule: a plain :root would override it.
  fresh = {key: value for key, value in _base_colors(new_mode).items()
           if key in _STRUCTURAL_KEYS or key not in elsewhere}
  lines = [f"  {key}: {value};" for key, value in fresh.items() if key not in declared]
  lines.append(f"  color-scheme: {new_mode};")
  # Then the rule's own content in its order, since a declaration after a
  # nested rule outranks it: a mode-owned colour takes the new mode's value
  # where it stood, an overridden custom property goes, and everything else
  # (a fallback pair, a nested rule, a line no pattern here reads) is kept.
  for node in body:
    name = (_declaration(node) or ("",))[0]
    if name.startswith("--"):
      if winner_at.get(node.start) != name:
        continue
      if mode_owned(name, declared[name]):
        if name in fresh:
          lines.append(f"  {name}: {fresh[name]};")
        continue
    elif name == "color-scheme":
      continue
    source = owner[node.start:node.end].rstrip(_CSS_WS)
    lines.append(f"  {source}" + ("" if node.body is not None or source.endswith(";") else ";"))
  rebuilt = f":root {{\n  /* Colors - {new_mode} theme */\n" + "\n".join(lines) + "\n}"
  prelude = owner[:prelude_end].strip(_CSS_WS)
  rewritten = "\n\n".join(part for part in (prelude, before, rebuilt, after) if part) + "\n"
  if rewritten.startswith("\ufeff"):
    # `before.strip(_CSS_WS)` may discard the whitespace that made this FEFF
    # an interior selector character. Never encode it at byte zero as a BOM.
    rewritten = " " + rewritten
  return signature + rewritten


def _other_mode(mode: str) -> str:
  return "dark" if mode == "light" else "light"


@functools.lru_cache(maxsize=1)
def _toggle_preview(css: str, mode: str, custom: str = "") -> tuple[str, str, str]:
  """(css, bg, mode) of the theme the switch would save. Rebuilding it costs
  far more than serving the theme, so the one current preview is kept until
  the effective theme changes. `custom` is the saved customization (JSON):
  its rule is worked out again for the other mode."""
  new_mode = _other_mode(mode)
  toggled = toggled_theme_css(css, mode, new_mode)
  if custom:
    from app import theme_custom

    toggled += theme_custom.css_for(json.loads(custom), toggled, new_mode)
  preview = _served_theme(toggled)
  return preview["css"], preview["bg"], new_mode


def theme_with_toggle(data_dir: str) -> dict:
  """`theme_data` plus `toggle`: the `{css, bg, mode}` the light/dark switch
  would produce, so the shell paints it on tap before the save returns.
  Only `GET /api/theme` carries it; page slots stay `theme_data`."""
  bundle = load_effective_theme(data_dir)
  data = theme_data(data_dir, bundle)
  try:
    from app import theme_custom

    custom = json.dumps(theme_custom.read(data_dir), sort_keys=True)
    css, bg, mode = _toggle_preview(bundle.source, bundle.mode, custom if custom != "{}" else "")
  except UnreadableThemeCss:
    return data  # the switch will refuse with its reason
  except Exception:
    # The preview only makes the tap instant; without it the switch waits for
    # the save. It must never stop the theme itself from loading.
    _log.warning("theme toggle preview failed", exc_info=True)
    return data
  return {**data, "toggle": {"css": css, "bg": bg, "mode": mode}}


def set_theme_mode(data_dir: str, mode: str) -> bool:
  """Switch the saved theme to `mode`, rewriting theme.css from its current
  contents on disk.  Returns False when `mode` is already saved."""
  from app.storage_io import atomic_write

  with THEME_CSS_LOCK:
    try:
      source = _read_theme_source(data_dir)
    except UnicodeDecodeError:
      # The shell serves the default for it, but rewriting from that default
      # would replace the owner's file.
      raise UnreadableThemeCss(
        "theme.css is not UTF-8 text, so the light/dark switch cannot "
        "rewrite it. Fix the file, then switch again.") from None
    old_mode = _theme_mode_for(data_dir, source)
    if mode == old_mode:
      return False
    # Toggle from the saved source, not the served Unicode string: the latter
    # deliberately omits a leading UTF-8 signature and must not erase it on
    # the next disk write. The toggle itself ignores any generated block.
    _write_theme_css(data_dir, toggled_theme_css(source if source is not None else DEFAULT_THEME,
                                               old_mode, mode))
    atomic_write(Path(data_dir) / "shared" / "theme-mode", json.dumps(mode))
    return True


def frame_content_rev(data_dir: str) -> str:
  """Short content hash of the shared app-frame.html, injected into
  index.html as `<meta name="mobius-frame-rev">` so AppCanvas can fold it into
  the frame URL's `?v=` cache-buster. `app.updated_at` (the rest of `?v=`)
  only advances on an app EDIT, not when the shared app-frame.html is
  REDEPLOYED — so without this rev the service worker keeps serving the stale
  frame until a 2nd-open background revalidate. Mirrors the content hash in
  routes/app_runtime.py `_frame_etag`, which the SW cache KEY (unlike the
  HTTP ETag)
  ignores. Keep the path candidates in sync with the `/frame` route.
  """
  frame_path = _resolve_frame_path(data_dir)
  if frame_path is None:
    return ""
  return hashlib.sha256(frame_path.read_bytes()).hexdigest()[:16]


class EffectiveTheme(NamedTuple):
  """The bundle of theme facts a single page render needs, computed from
  one read each of theme.css + theme-mode + one hash of app-frame.html.

  Produced by `load_effective_theme` and threaded into both `theme_data`
  (the JSON-slot bundle) and the `/frame` ETag so a request resolves the
  theme ONCE instead of `theme_data` + `get_bg_color` + `get_theme_mode` +
  `frame_content_rev` each re-reading the same files.
  `css` is the effective (core-var-augmented) CSS; `bg` is its --bg; `mode`
  is "dark"/"light"; `rev` is the app-frame.html content hash.
  """

  css: str
  bg: str
  mode: str
  rev: str
  source: str = DEFAULT_THEME


# mtime+size-keyed memo for load_effective_theme. Keyed on the
# (mtime_ns, size) of theme.css + theme-mode + the resolved app-frame.html
# path, so a write to any of them changes the key and misses (recomputes)
# exactly once. stat() is cheap; the saved work is the theme.css read +
# _ensure_core_vars regex pass + the app-frame.html hash. Stale-key
# tolerance: stat granularity means a sub-tick write that preserves size
# could in theory under-invalidate, but theme writes go through the storage
# layer (which rewrites the whole file → mtime advances), so this matches
# the existing content-hash freshness model used by _frame_etag.
_EFFECTIVE_THEME_MEMO: dict[str, tuple[tuple, EffectiveTheme]] = {}


def _stat_key(path: Path) -> tuple[int, int]:
  """(mtime_ns, size) for a file, or (0, 0) if it's missing."""
  try:
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)
  except OSError:
    return (0, 0)


def load_effective_theme(data_dir: str) -> EffectiveTheme:
  """Resolve the active theme in a single pass: read theme.css + theme-mode
  once and hash app-frame.html once, returning the (css, bg, mode, rev)
  bundle every page render needs.

  Memoized on the stat-key of the three source files (see
  `_EFFECTIVE_THEME_MEMO`): a theme write changes the key and recomputes
  once, then subsequent requests hit the memo. Behavior is identical to
  calling get_theme_css / get_bg_color / get_theme_mode / frame_content_rev
  separately — this just avoids re-reading the same files 4x per request.
  """
  base = Path(data_dir) / "shared"
  theme_path = base / "theme.css"
  mode_path = base / "theme-mode"
  frame_path = _resolve_frame_path(data_dir)
  key = (
    _stat_key(theme_path),
    _stat_key(mode_path),
    _stat_key(base / "customization.json"),
    _stat_key(frame_path) if frame_path else (0, 0),
  )
  cached = _EFFECTIVE_THEME_MEMO.get(data_dir)
  if cached is not None and cached[0] == key:
    return cached[1]

  saved_source = _theme_source(data_dir)
  source = saved_source if saved_source is not None else DEFAULT_THEME
  mode = _theme_mode_for(data_dir, saved_source)
  css = _effective_css(saved_source, _custom_css(data_dir, source, mode))
  bg = _theme_bg(css)
  rev = (
    hashlib.sha256(frame_path.read_bytes()).hexdigest()[:16]
    if frame_path else ""
  )
  bundle = EffectiveTheme(css=css, bg=bg, mode=mode, rev=rev, source=source)
  _EFFECTIVE_THEME_MEMO[data_dir] = (key, bundle)
  return bundle


def _resolve_frame_path(data_dir: str) -> Path | None:
  """First existing app-frame.html among the served platform and baked
  locations — the same candidate list frame_content_rev uses."""
  candidates = [
    Path(data_dir) / "platform" / "frontend" / "public" / "app-frame.html",
    # Repo-relative dev/test fallback (== served clone in-container).
    Path(__file__).resolve().parents[2] / "frontend" / "public" / "app-frame.html",
    Path("/app/app-frame.html"),
  ]
  return next((p for p in candidates if p.exists()), None)


def theme_data(data_dir: str, bundle: "EffectiveTheme | None" = None) -> dict:
  """The effective theme as the client-paintable data bundle:
  `{"css": ..., "bg": ..., "mode": ...}`.

  This is the theme-as-data handoff. `main.py` serializes this dict into
  the page's `<script type="application/json" id="__mobius-theme__">`
  slot (with a `</`-escape + U+2028/U+2029 escape so embedded CSS
  containing `</script>` can't break out of the slot), and the client's
  pre-paint script + `applyTheme` read it back. It replaces the old
  server-side `<style>` injection (`inject_theme_into_html`, removed):
  the server now hands the client DATA, not pre-rendered HTML, so the
  client owns the cascade and there is exactly one theme `<style>` block
  (the client's `<style id="mobius-theme">`).

  `css` is the effective (core-var-augmented) CSS — the same value the
  old injection used and that `GET /api/theme` returns. It is passed
  through VERBATIM (no `</style>` escaping here): the client injects it
  via `<style>`.textContent, which the HTML parser never reparses, so the
  HTML-parser `</style>` breakout does not apply. The slot's own breakout vector
  (an embedded `</script>`) is closed by the JSON serializer's escape in
  `main.py`.

  `bundle`: pass a precomputed `load_effective_theme(data_dir)` to skip
  the per-call file reads (the `/frame` route resolves the bundle once
  for its ETag and can thread it here). When omitted it's computed.
  """
  if bundle is None:
    bundle = load_effective_theme(data_dir)
  return {"css": bundle.css, "bg": bundle.bg, "mode": bundle.mode}
