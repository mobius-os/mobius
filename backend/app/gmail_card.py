"""What an email says, for the card on which the owner approves sending it.

The email was written by an agent and may quote a stranger's, so the card
claims no more than it can show: every part that is not the email's own text is
listed as a file, a second version that says something else is shown as well,
and formatting that could hide, add or move words is named instead of guessed at.
"""

from __future__ import annotations

import base64
import re
import string
import unicodedata
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from html.parser import HTMLParser

from app.connection_files import SentFile, owner_summary, plain

# The most of an email's text a card shows. The rest is counted on it, and a
# draft that changes after the card is not sent, so it can be read in Gmail.
_TEXT_CHARS = 12_000
_MARKS = re.compile(f"[{re.escape(string.punctuation)}]")
# Joins emoji and some scripts' letters: common, and hides nothing.
_JOINERS = "\u200c\u200d"


def files_lines(payload: dict) -> str:
  """The email's files, by name and size."""
  return owner_summary(_files(payload))


def email_lines(payload: dict) -> list[str]:
  """Everything the email says besides its sender: whom it reaches, its
  subject, its files and its text."""
  lines = _header_lines(payload)
  if files := files_lines(payload):
    lines += [files, "*Möbius does not show what is in a file.*  "]
  return [*lines, "", *_text_lines(payload)]


def decoded(value: str) -> str:
  try:
    return str(make_header(decode_header(value)))
  except (HeaderParseError, LookupError, UnicodeError):
    return value


def _header_lines(payload: dict) -> list[str]:
  lines = []
  for name in ("Reply-To", "To", "Cc", "Bcc", "Subject"):
    for header in payload.get("headers") or []:
      if str(header.get("name")).casefold() == name.casefold() and str(header.get("value") or "").strip():
        lines.append(f"**{name}:** {plain(decoded(str(header['value'])))}  ")
  return lines


def _text_lines(payload: dict) -> list[str]:
  texts: dict[str, list[str]] = {"text/plain": [], "text/html": []}
  unread = _collect_text(payload, texts)
  written = "\n".join(texts["text/plain"]).strip()
  shown = "\n".join(map(_html_text, texts["text/html"])).strip()
  lines = []
  if not all(map(_reads_as_written, texts["text/html"])):
    lines += ["**This email’s formatting may hide, add or move words that are not shown here as people "
              "will see them. Read the draft in Gmail before you allow it.**  ", ""]
  if shown:
    lines += ["**Text**, without its formatting:  ", *_as_typed(shown)]
    # Most apps show the formatted version; one that says something else is
    # still sent, to people whose app shows plain text.
    if written and not _same_words(written, shown):
      lines += ["", "**Plain-text version**, which is not the same:  ", *_as_typed(written)]
  elif written:
    lines += ["**Text:**  ", *_as_typed(written)]
  elif not unread:
    lines.append("*The email has no text.*  ")
  if unread:
    lines += ["", "*Möbius could not read all of its text. Read it in Gmail before you allow it.*  "]
  return lines


def _kind(part: dict) -> str:
  return str(part.get("mimeType") or "").casefold()


def _is_file(part: dict) -> bool:
  """Whether a part is anything but the email's own text: named, marked as an
  attachment, another email, or a type mail apps treat in their own way (a
  calendar invitation, say). A group of parts is none itself."""
  disposition = next((
    str(header.get("value")) for header in part.get("headers") or []
    if str(header.get("name")).casefold() == "content-disposition"
  ), "")
  if part.get("filename") or disposition.partition(";")[0].strip().casefold() == "attachment":
    return True
  return not _kind(part).startswith("multipart/") and _kind(part) not in ("text/plain", "text/html")


def _files(part: dict) -> list[SentFile]:
  """The files in one part of an email and the parts inside it."""
  files = [file for inner in part.get("parts") or [] for file in _files(inner)]
  if _is_file(part):
    name = part.get("filename") or f"unnamed file, {_kind(part) or 'unknown type'}"
    files.insert(0, SentFile(name, name, (part.get("body") or {}).get("size") or 0))
  return files


def _collect_text(part: dict, texts: dict[str, list[str]]) -> bool:
  """Add the text shown as the email itself to ``texts``; whether any of it
  could not be read."""
  if _is_file(part):
    return False
  unread = False
  for inner in part.get("parts") or []:
    unread = _collect_text(inner, texts) or unread
  if _kind(part) not in texts:
    return unread
  body = part.get("body") or {}
  data = body.get("data")
  if not isinstance(data, str):
    return unread or bool(body.get("size"))
  try:
    # Gmail gives every text part as UTF-8, whatever the email itself uses.
    texts[_kind(part)].append(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8"))
  except ValueError:
    return True
  return unread


class _HtmlText(HTMLParser):
  """An HTML email's words, with each link's address and each image marked."""

  _BREAKS = frozenset("address article blockquote br dd div dl dt footer form h1 h2 h3 h4 h5 h6 header hr li "
                      "ol p pre section table tr ul".split())
  _UNSEEN = frozenset(("script", "style"))

  def __init__(self):
    super().__init__(convert_charrefs=True)
    self.out: list[str] = []
    self.unseen = 0

  def handle_starttag(self, tag, attrs):
    given = dict(reversed(attrs))  # like browsers, the first of a repeated one counts
    if tag in self._UNSEEN:
      self.unseen += 1
    elif tag in self._BREAKS:
      self.out.append("\n")
    elif tag == "a" and given.get("href"):
      self.out.append(f"<{given['href']}> ")
    elif tag == "img":
      self.out.append(f"[image: {given.get('alt') or 'no description'}]")

  def handle_endtag(self, tag):
    if tag in self._UNSEEN:
      self.unseen = max(0, self.unseen - 1)
    elif tag in self._BREAKS:
      self.out.append("\n")

  def handle_data(self, data):
    if not self.unseen:
      self.out.append(re.sub(r"\s+", " ", data))


def _html_text(html: str) -> str:
  parser = _HtmlText()
  parser.feed(html)
  parser.close()
  text = "\n".join(line.strip() for line in "".join(parser.out).split("\n"))
  return re.sub(r"\n{3,}", "\n\n", text)


# HTML whose words people see as ``_html_text`` reads them: well-formed, only
# these tags, and only attributes and styles that cannot hide, add or move any.
# A list of what is safe, never of what is not: mail apps keep adding ways.
_TAG = re.compile(
  r"<(?P<end>/?)(?P<name>[a-zA-Z][a-zA-Z0-9]*)"
  r"(?P<attrs>(?:\s+[a-zA-Z][a-zA-Z-]*(?:=(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*)\s*/?>")
_ATTR = re.compile(r"\s+([a-zA-Z][a-zA-Z-]*)(?:=(\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?")
_DOCTYPE = re.compile(r"\s*<!doctype html[^<>]*>", re.IGNORECASE)
_ROWS = {
  "table": {"thead", "tbody", "tfoot", "tr"}, "thead": {"tr"}, "tbody": {"tr"}, "tfoot": {"tr"}, "tr": {"td", "th"},
}
_VOID = frozenset(("br", "hr", "img"))
_TAGS = frozenset("a b blockquote body code div em h1 h2 h3 h4 h5 h6 head html i li ol p pre s span strong td th u "
                  "ul".split()) | _VOID | set(_ROWS)
_ATTRS = frozenset("align alt border cellpadding cellspacing cite class colspan height href id lang rel rowspan "
                   "src target title valign width".split())
_STYLE = re.compile(
  r"(?:(?:margin|padding)(?:-(?:top|right|bottom|left))?:(?:\d{1,2}(?:\.\d+)?(?:px|pt|em|ex)?|auto|\s)+"
  r"|border(?:-(?:top|right|bottom|left|collapse|width|style|color))*:[\w#(),.% ]+"
  r"|font-(?:family|style|weight):[\w\"', -]+|text-align:(?:left|start|center|right)"
  r"|text-decoration:(?:none|underline|line-through)|white-space:(?:normal|pre-wrap)"
  r"|(?:word-break|overflow-wrap|word-wrap):[a-z-]+)", re.IGNORECASE)


def _reads_as_written(html: str) -> bool:
  at = doctype.end() if (doctype := _DOCTYPE.match(html)) else 0
  open_tags: list[str] = []
  while at < len(html):
    parent = open_tags[-1] if open_tags else ""
    if html[at] != "<":
      end = html.find("<", at)
      end = len(html) if end < 0 else end
      if parent in _ROWS and html[at:end].strip():
        return False  # shown above the table, not in it
      at = end
      continue
    tag = _TAG.match(html, at)
    if tag is None or (name := tag["name"].lower()) not in _TAGS:
      return False
    at = tag.end()
    if tag["end"]:
      if name != parent or tag["attrs"]:
        return False
      open_tags.pop()
      continue
    if not _harmless(_ATTR.findall(tag["attrs"])) or (parent in _ROWS and name not in _ROWS[parent]):
      return False
    if name == "a" and "a" in open_tags:
      return False
    if name not in _VOID:
      open_tags.append(name)
  return not open_tags


def _harmless(attrs: list[tuple[str, str]]) -> bool:
  names = [name.lower() for name, _ in attrs]
  if len(set(names)) < len(names):
    return False
  for name, value in zip(names, (value.strip("\"'") for _, value in attrs)):
    if name == "dir":
      if value.lower() not in ("ltr", "auto"):
        return False
    elif name == "style":
      if not all(_STYLE.fullmatch(re.sub(r"\s*:\s*", ":", rule.strip(), count=1))
                 for rule in value.replace("&quot;", "'").split(";") if rule.strip()):
        return False
    elif name not in _ATTRS:
      return False
  return True


def _same_words(written: str, shown: str) -> bool:
  """Whether the plain-text version says what the formatted one does, down to
  its marks. It may leave out a link's address or an image; it adds nothing."""
  def words(text: str) -> str:
    return re.sub(r"\s", "", re.sub(r"(?m)^[>\s]+", "", text))  # quoted lines start with ">"
  bare = re.sub(r"<[^<>\s]*> |\[image: [^\]]*\]", "", shown)
  return words(written) in (words(shown), words(bare))


def _as_typed(text: str) -> list[str]:
  """``text`` as Markdown that shows it as it is: it cannot add formatting,
  links or lines of the card's own, nor reorder or hide its letters."""
  rest = len(text) - _TEXT_CHARS
  lines, dropped = [], False
  for line in text[:_TEXT_CHARS].splitlines():
    kept = "".join(
      char for char in line.expandtabs(2) if char in _JOINERS or unicodedata.category(char) not in ("Cf", "Cc"))
    dropped = dropped or len(kept) < len(line.expandtabs(2))
    indent = len(kept) - len(kept.lstrip())
    lines.append("\u00a0" * indent + _MARKS.sub(r"\\\g<0>", kept.strip()) + "  " if kept.strip() else "")
  if dropped:
    lines += ["", "*It has invisible characters, left out here, that can change the order it is read in. "
              "Read it in Gmail before you allow it.*  "]
  if rest > 0:
    lines += ["", f"*{rest:,} more characters are not shown. Read the whole draft in Gmail before you allow it.*  "]
  return lines
