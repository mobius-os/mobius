"""UI check for mini-app source: warnings, never errors.

It reads the app's JSX/JS/CSS text and points at the places where an app is
likely to drift from the Möbius look: a part redrawn by hand that
``@mobius/ui`` already provides, a raw colour instead of a theme variable,
meaning-bearing text under 12px, and the Sparkle mark used for anything but
the agent thinking. validate-app.py prints these as ``[WARN ] ui:`` lines; an
app that has a reason (a game board, a chart, a brand colour) keeps its code.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass

KIT_SPECIFIER = "@mobius/ui"
_SOURCE_EXTS = (".jsx", ".js", ".tsx", ".ts", ".mjs", ".css")
_MAX_PER_RULE = 3
# Tests, builds and vendored code are not the interface the owner sees.
_SKIPPED = re.compile(r"(?:^|/)(?:node_modules|tests?|__tests__|dist|build|vendor|public)/|\.min\.[cm]?js$|\.(?:test|spec)\.[cm]?[jt]sx?$")

# var(--name, #fff) keeps a fallback colour on purpose; strip var() first.
_VAR_CALL = re.compile(r"var\(\s*--[\w-]+\s*,[^()]*(?:\([^()]*\)[^()]*)*\)")
_RAW_COLOUR = re.compile(
  r"(?<![\w-])#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b"
  r"|\b(?:rgb|rgba|hsl|hsla)\(\s*\d"
)
# Not colours: an HTML entity (&#039;), a link to a place on the page (#add), and
# an element's id in a selector (`#fab {`, `#feed .row`, `querySelector('#fab')`).
_NOT_COLOUR_BEFORE = re.compile(
  r"&$|(?:\b(?:href|url|to|id)\s*[=:(]\s*\{?|\bhash\s*[!=]==?\s*"
  r"|\b(?:querySelector(?:All)?|closest|matches)\(\s*)[\"'`]?$"
)
_NOT_COLOUR_AFTER = re.compile(r"\s*(?:\{|[:.>\[][\w\s-])")
# "Order #123" and "Merged (#123)" are text. Three or four digits are a colour
# only in the value of a colour property (or a name that says so), or after a
# border or shadow keyword: `color: #333`, `stroke="#333"`, `1px solid #333`.
_COLOUR_BEFORE = re.compile(
  r"(?:(?:colou?r|background|border|outline|fill|stroke|shadow|gradient|\bbg|--[\w-]+)[\w-]*[\"']?\s*[:=(][^;:=<>\n]*"
  r"|\b(?:solid|dashed|dotted|double|inset)\s+)$",
  re.IGNORECASE,
)
# See-through black is a shadow or the backdrop of a sheet in every theme.
_SHADE = re.compile(r"rgba?\(\s*0\s*[,\s]\s*0\s*[,\s]\s*0\s*[,/]")
# `font-size: 10px`, `fontSize: '10px'`, and React's plain number `fontSize: 10`.
_SMALL_TEXT = re.compile(r"font-?[sS]ize\s*:\s*['\"]?(\d+(?:\.\d+)?)px|fontSize\s*:\s*(\d+(?:\.\d+)?)(?=\s*[,}])")
_SPARKLE = re.compile(r"\bSparkle\b")
_KIT_IMPORT = re.compile(r"from\s+['\"]@mobius/ui['\"]")
_EXEMPT = re.compile(r"mobius-ui:\s*allow\b")

# Comments, and the quoted strings that may hold `/*` or `//` without being one
# (accept="image/*"). An apostrophe inside a word opens no string.
_COMMENT_OR_STRING = re.compile(
  r"(?P<string>\"(?:\\.|[^\"\\\n])*\"|(?<!\w)'(?:\\.|[^'\\\n])*')"
  r"|/\*.*?\*/|(?<![:'\"])//[^\n]*",
  re.S,
)

# The start of an HTML tag, up to the attribute looked for. Lowercase only: a
# component such as `<Popover role="menu">` is the kit's own. An arrow function
# in a handler does not end the tag.
_TAG = r"<[a-z][\w-]*\b(?:=>|[^<>])*?"

# A hand-built part the kit already has: (pattern, what it is, kit part).
_HAND_BUILT = (
  (re.compile(r"<input\b(?:=>|[^<>])*?(?:type=[\"']search[\"']|placeholder=[\"']Search\b)"), "a search field", "SearchField"),
  (re.compile(_TAG + r"role=[\"']tablist[\"']"), "a tab bar", "Tabs"),
  (re.compile(r"<dialog\b|" + _TAG + r"role=[\"'](?:alert)?dialog[\"']"), "a dialog or sheet", "Modal / BottomSheet / ConfirmDialog"),
  (re.compile(_TAG + r"role=[\"']switch[\"']"), "a switch", "Switch"),
  (re.compile(_TAG + r"role=[\"']menu[\"']"), "a menu", "DropdownMenu"),
  (re.compile(r"<select\b"), "a picker (without `appearance: none` and its own arrow, the browser puts one against the right edge)", "Select"),
  (re.compile(_TAG + r"className=(?:\{[^{}\"'`]*)?[\"'`][^\"'`]*\b[tT]oast\b"), "a toast", "useToast"),
)


@dataclass(frozen=True)
class UiFinding:
  path: str
  line: int
  message: str

  def format(self) -> str:
    return f"[WARN ] ui: {self.path}:{self.line}: {self.message}"


def _comment_spans(text: str) -> list[tuple[int, int]]:
  return [m.span() for m in _COMMENT_OR_STRING.finditer(text) if m.group("string") is None]


def _in_spans(index: int, spans: list[tuple[int, int]]) -> bool:
  return any(start <= index < end for start, end in spans)


def _is_colour(text: str, match: re.Match[str]) -> bool:
  value = match.group(0)
  if not value.startswith("#"):
    return not _SHADE.match(text, match.start())
  before = text[max(0, match.start() - 80):match.start()]
  if _NOT_COLOUR_BEFORE.search(before) or _NOT_COLOUR_AFTER.match(text, match.end()):
    return False
  return not value[1:].isdigit() or len(value) > 5 or bool(_COLOUR_BEFORE.search(before))


def check_ui(tree: dict[str, str], entry: str | None = None) -> list[UiFinding]:
  """Return UI warnings for the app's source files (path -> text).

  `entry` is the manifest's entry file, named when the whole app is meant.
  """
  sources = {
    path: text for path, text in sorted(tree.items())
    if path.endswith(_SOURCE_EXTS) and text and not _SKIPPED.search(path)
  }
  findings: list[UiFinding] = []
  uses_kit = any(_KIT_IMPORT.search(text) for text in sources.values())
  counts: dict[str, int] = {}

  def add(rule: str, path: str, line: int, message: str) -> None:
    counts[rule] = counts.get(rule, 0) + 1
    if counts[rule] <= _MAX_PER_RULE:
      findings.append(UiFinding(path, line, message))

  for path, text in sources.items():
    comments = _comment_spans(text)
    lines = text.split("\n")
    breaks = [match.start() for match in re.finditer("\n", text)]

    def line_of(index: int) -> int:
      return bisect_left(breaks, index) + 1

    def exempt(start: int, end: int | None = None) -> bool:
      first, last = line_of(start), line_of(end or start)
      return any(_EXEMPT.search(line) for line in lines[first - 1:last])

    stripped = _VAR_CALL.sub(lambda m: " " * len(m.group(0)), text)
    for match in _RAW_COLOUR.finditer(stripped):
      if not _is_colour(stripped, match) or _in_spans(match.start(), comments) or exempt(match.start()):
        continue
      add("colour", path, line_of(match.start()),
          f"raw colour `{match.group(0).rstrip('(').strip()}`: use a theme variable "
          "(--text, --muted, --surface, --border, --accent…) so the app follows the "
          "Möbius theme; keep a raw value only for real domain colour and mark the "
          "line `mobius-ui: allow`")

    for match in _SMALL_TEXT.finditer(text):
      size = match.group(1) or match.group(2)
      if 0 < float(size) < 12 and not _in_spans(match.start(), comments) and not exempt(match.start()):
        add("small", path, line_of(match.start()),
            f"{size}px text: labels, status and controls are at least 12px "
            "(a chart tick or map label may be smaller; mark it `mobius-ui: allow`)")

    for match in _SPARKLE.finditer(text):
      if _in_spans(match.start(), comments) or exempt(match.start()):
        continue
      add("sparkle", path, line_of(match.start()),
          "the Sparkle mark means the agent is thinking in Möbius; use another icon "
          "for decoration, empty states or AI-free features")
      break

    for pattern, what, part in _HAND_BUILT:
      for match in pattern.finditer(text):
        if _in_spans(match.start(), comments) or exempt(match.start(), match.end()):
          continue
        add(f"hand:{part}", path, line_of(match.start()),
            f"{what} drawn by hand: `{part}` from {KIT_SPECIFIER} already has the "
            "Möbius look, keyboard and screen-reader behaviour")
        break

  opted_out = any(_EXEMPT.search(text.split("\n", 1)[0]) for text in sources.values())
  if sources and not uses_kit and not opted_out:
    first = entry if entry in sources else next(iter(sources))
    findings.insert(0, UiFinding(first, 1,
      f"the app does not use {KIT_SPECIFIER}: in a new app build headers, buttons, fields, lists, "
      "sheets and states from it so the app looks like Möbius and gets later fixes; "
      "leave an existing app's look alone unless its owner asked for a redesign "
      "(a full-canvas app such as a game says `mobius-ui: allow` on its first line)"))

  for rule, total in counts.items():
    if total > _MAX_PER_RULE:
      label = rule.split(":", 1)[-1]
      findings.append(UiFinding("…", 0, f"{total - _MAX_PER_RULE} more `{label}` warning(s) not shown"))
  return findings
