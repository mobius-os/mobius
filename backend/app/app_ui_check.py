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
# Not colours: an HTML entity (&#039;), a link to a place on the page (#add).
_NOT_COLOUR_BEFORE = re.compile(r"&$|(?:href|url|to|id)\s*[=:(]\s*\{?[\"'`]?$")
# "Order #123" is text; "1px solid #333" and `color: #333` are colours.
_COLOUR_BEFORE = re.compile(r"(?:[\"'`:,(=]|\b(?:solid|dashed|dotted|double|inset)|\d(?:px|%|em|rem)?)\s*$")
_SMALL_TEXT = re.compile(r"font-?[sS]ize\s*:\s*['\"]?(\d+(?:\.\d+)?)px")
_SPARKLE = re.compile(r"\bSparkle\b")
_KIT_IMPORT = re.compile(r"from\s+['\"]@mobius/ui['\"]")
_EXEMPT = re.compile(r"mobius-ui:\s*allow\b")

# A hand-built part the kit already has: (pattern, what it is, kit part).
_HAND_BUILT = (
  (re.compile(r"<input\b[^>]*(?:type=[\"']search[\"']|placeholder=[\"']Search\b)"), "a search field", "SearchField"),
  (re.compile(r"role=[\"']tablist[\"']"), "a tab bar", "Tabs"),
  (re.compile(r"<dialog\b|role=[\"'](?:alert)?dialog[\"']"), "a dialog or sheet", "Modal / BottomSheet / ConfirmDialog"),
  (re.compile(r"role=[\"']switch[\"']"), "a switch", "Switch"),
  (re.compile(r"role=[\"']menu[\"']"), "a menu", "DropdownMenu"),
  (re.compile(r"className=[\"'{`][^\"'`}]*\btoast\b", re.IGNORECASE), "a toast", "useToast"),
)


@dataclass(frozen=True)
class UiFinding:
  path: str
  line: int
  message: str

  def format(self) -> str:
    return f"[WARN ] ui: {self.path}:{self.line}: {self.message}"


def _line_of(text: str, index: int) -> int:
  return text.count("\n", 0, index) + 1


def _comment_spans(text: str) -> list[tuple[int, int]]:
  spans = [m.span() for m in re.finditer(r"/\*.*?\*/", text, re.S)]
  spans += [m.span() for m in re.finditer(r"(?m)(?<![:'\"])//[^\n]*", text)]
  return spans


def _in_spans(index: int, spans: list[tuple[int, int]]) -> bool:
  return any(start <= index < end for start, end in spans)


def _is_colour(text: str, match: re.Match[str]) -> bool:
  value = match.group(0)
  if not value.startswith("#"):
    return True
  before = text[max(0, match.start() - 24):match.start()]
  if _NOT_COLOUR_BEFORE.search(before):
    return False
  return not value[1:].isdigit() or len(value) > 5 or bool(_COLOUR_BEFORE.search(before))


def check_ui(tree: dict[str, str]) -> list[UiFinding]:
  """Return UI warnings for the app's source files (path -> text)."""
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
    lines = text.splitlines()

    def exempt(index: int) -> bool:
      line = _line_of(text, index)
      return bool(_EXEMPT.search(lines[line - 1])) if line <= len(lines) else False

    stripped = _VAR_CALL.sub(lambda m: " " * len(m.group(0)), text)
    for match in _RAW_COLOUR.finditer(stripped):
      if not _is_colour(stripped, match) or _in_spans(match.start(), comments) or exempt(match.start()):
        continue
      add("colour", path, _line_of(text, match.start()),
          f"raw colour `{match.group(0).rstrip('(').strip()}`: use a theme variable "
          "(--text, --muted, --surface, --border, --accent…) so the app follows the "
          "Möbius theme; keep a raw value only for real domain colour and mark the "
          "line `mobius-ui: allow`")

    for match in _SMALL_TEXT.finditer(text):
      if float(match.group(1)) < 12 and not _in_spans(match.start(), comments) and not exempt(match.start()):
        add("small", path, _line_of(text, match.start()),
            f"{match.group(1)}px text: labels, status and controls are at least 12px "
            "(a chart tick or map label may be smaller; mark it `mobius-ui: allow`)")

    for match in _SPARKLE.finditer(text):
      if _in_spans(match.start(), comments) or exempt(match.start()):
        continue
      add("sparkle", path, _line_of(text, match.start()),
          "the Sparkle mark means the agent is thinking in Möbius; use another icon "
          "for decoration, empty states or AI-free features")
      break

    for pattern, what, part in _HAND_BUILT:
      match = pattern.search(text)
      if match and not _in_spans(match.start(), comments) and not exempt(match.start()):
        add(f"hand:{part}", path, _line_of(text, match.start()),
            f"{what} drawn by hand: `{part}` from {KIT_SPECIFIER} already has the "
            "Möbius look, keyboard and screen-reader behaviour")

  opted_out = any(_EXEMPT.search(text.split("\n", 1)[0]) for text in sources.values())
  if sources and not uses_kit and not opted_out:
    first = next(iter(sources))
    findings.insert(0, UiFinding(first, 1,
      f"the app does not use {KIT_SPECIFIER}: build headers, buttons, fields, lists, "
      "sheets and states from it so the app looks like Möbius and gets later fixes "
      "(a full-canvas app such as a game says `mobius-ui: allow` on its first line)"))

  for rule, total in counts.items():
    if total > _MAX_PER_RULE:
      label = rule.split(":", 1)[-1]
      findings.append(UiFinding("…", 0, f"{total - _MAX_PER_RULE} more `{label}` warning(s) not shown"))
  return findings
