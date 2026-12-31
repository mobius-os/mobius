"""What an email says, for the card on which the owner approves sending it.

The email was written by an agent and may quote a stranger's, so the card
claims no more than it can show: every part that is not the email's own text is
listed as a file, a second version that says something else is shown as well,
and formatting that could hide, add or move words is named instead of guessed at.
"""

from __future__ import annotations

import base64
import html as html_entities
import re
import string
import unicodedata
from email.errors import MessageError
from email.header import decode_header, make_header
from html.parser import HTMLParser
from urllib.parse import quote

from app.connection_files import SentFile, owner_summary, plain

# The most of an email's text a card shows. The rest is counted on it, and a
# draft that changes after the card is not sent, so it can be read in Gmail.
_TEXT_CHARS = 12_000
# The most of an email's HTML that is read. Longer is named on the card.
_HTML_CHARS = 200_000
# The most of its header lines that is decoded: Python's decoder takes time that
# grows with the square of the length. The rest is shown as it was written.
_HEADER_CHARS = 20_000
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


def decoded(value: str, unreadable: str) -> str:
  """A header's words; ``unreadable`` when Python cannot decode them."""
  try:
    return str(make_header(decode_header(value)))
  except (MessageError, LookupError, ValueError):
    return unreadable


def _header_lines(payload: dict) -> list[str]:
  lines, left = [], _HEADER_CHARS
  for name in ("Reply-To", "To", "Cc", "Bcc", "Subject"):
    for header in payload.get("headers") or []:
      value = str(header.get("value") or "")
      if str(header.get("name")).casefold() == name.casefold() and value.strip():
        if len(value) <= left:
          left -= len(value)
          value = decoded(value, unreadable=value)
        lines.append(f"**{name}:** {plain(value)}  ")
  return lines


def _text_lines(payload: dict) -> list[str]:
  texts: dict[str, list[str]] = {"text/plain": [], "text/html": []}
  unread = _collect_text(payload, texts)
  written = "\n".join(texts["text/plain"]).strip()
  html = "\n".join(texts["text/html"])
  shown, unlinked, pictures = _html_text(html[:_HTML_CHARS])
  lines = []
  # Mail apps may show only one of several texts of the same type.
  if max(map(len, texts.values())) > 1 or not _reads_as_written(html):
    lines += ["**This email’s formatting may hide, add or move words that are not shown here as people "
              "will see them. Read the draft in Gmail before you allow it.**  ", ""]
  if shown:
    lines += ["**Text**, without its formatting:  ", *_as_typed(shown)]
    # Most apps show the formatted version; one that says something else is
    # still sent, to people whose app shows plain text.
    if written and _words(written) not in (_words(shown), _words(unlinked)):
      lines += ["", "**Plain-text version**, which is not the same:  ", *_as_typed(written)]
  elif written:
    lines += ["**Text:**  ", *_as_typed(written)]
  elif not unread:
    lines.append("*The email has no text.*  ")
  if pictures:
    lines += ["", "*Möbius does not show what is in a picture.*  "]
  if unread:
    lines += ["", "*Möbius could not read all of its text. Read it in Gmail before you allow it.*  "]
  return lines


def _kind(part: dict) -> str:
  return str(part.get("mimeType") or "").casefold()


def _is_file(part: dict) -> bool:
  """Whether a part is anything but the email's own text: named, marked as an
  attachment, another email, or a type mail apps treat in their own way (a
  calendar invitation, say). A group of parts never is: what is in it is."""
  if _kind(part).startswith("multipart/"):
    return False
  disposition = next((
    str(header.get("value")) for header in part.get("headers") or []
    if str(header.get("name")).casefold() == "content-disposition"
  ), "")
  if part.get("filename") or disposition.partition(";")[0].strip().casefold() == "attachment":
    return True
  return _kind(part) not in ("text/plain", "text/html")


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
  """An HTML email's words, with each link's address, image, list item and
  table cell marked."""

  _BREAKS = frozenset("address article blockquote br dd div dl dt footer form h1 h2 h3 h4 h5 h6 header hr li "
                      "ol p pre section table tr ul".split())
  _UNSEEN = frozenset(("script", "style"))

  def __init__(self):
    super().__init__(convert_charrefs=True)
    self.out: list[tuple[str, bool]] = []  # (words, whether they are a link's address)
    self.lists: list[int | None] = []  # each open list's last number, None without numbers
    self.unseen = 0
    self.pictures = False

  def handle_starttag(self, tag, attrs):
    given = dict(reversed(attrs))  # like browsers, the first of a repeated one counts
    if tag in self._UNSEEN:
      self.unseen += 1
    elif tag in self._BREAKS:
      self._add("\n")
    if tag in ("ol", "ul"):
      self.lists.append(0 if tag == "ol" else None)
    elif tag == "li":
      if self.lists and self.lists[-1] is not None:
        self.lists[-1] += 1
      self._add(f"{self.lists[-1]}. " if self.lists and self.lists[-1] else "- ")
    elif tag in ("td", "th"):
      self._add(" | ")
    elif tag == "a" and given.get("href"):
      # Neither an address nor a description can end its mark early.
      self._add(f"<{re.sub(r'[<>]|\s', lambda char: quote(char[0]), given['href'])}> ", link=True)
    elif tag == "img":
      self.pictures = True
      described = " ".join((given.get("alt") or "no description").translate(str.maketrans("[]", "()")).split())
      # One that is not in the email can also change after it is approved.
      inside = (given.get("src") or "").strip().casefold().startswith("cid:")
      self._add(f"[image: {described}]" if inside else f"[image from the web: {described}]")

  def handle_endtag(self, tag):
    if tag in self._UNSEEN:
      self.unseen = max(0, self.unseen - 1)
    elif tag in self._BREAKS:
      self._add("\n")
    if tag in ("ol", "ul") and self.lists:
      self.lists.pop()

  def handle_data(self, data):
    if not self.unseen:
      self._add(re.sub(r"\s+", " ", data))

  def _add(self, words: str, *, link: bool = False):
    self.out.append((words, link))


def _html_text(html: str) -> tuple[str, str, bool]:
  """What an HTML email says, the same without its links' addresses, and
  whether it has pictures."""
  parser = _HtmlText()
  parser.feed(html)
  parser.close()

  def lines(parts) -> str:
    # A row's first cell needs no mark before it.
    text = "\n".join(line.strip().removeprefix("| ") for line in "".join(parts).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()
  return (lines(words for words, _ in parser.out), lines(words for words, link in parser.out if not link),
          parser.pictures)


# HTML whose words people see as ``_html_text`` reads them: well-formed, only
# these tags, and nothing that says where or how large words are. Tables,
# margins, sizes, colours and alignment are never taken for plain text: enough
# of any of them hides, covers or moves words. Every pattern reads a value in
# one way only, so none can run for long.
_WS = "[ \\t\\r\\n\\f]"  # HTML's own: a browser keeps any other space as text
_VALUE = r"\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+"
_TAG = re.compile(
  rf"<(?P<end>/?)(?P<name>[a-zA-Z][a-zA-Z0-9]*)"
  rf"(?P<attrs>(?:{_WS}+[a-zA-Z][a-zA-Z-]*(?:=(?:{_VALUE}))?)*){_WS}*/?>")
_ATTR = re.compile(rf"{_WS}+([a-zA-Z][a-zA-Z-]*)(?:=({_VALUE}))?")
_DOCTYPE = re.compile(r"\s*<!doctype html[^<>]*>", re.IGNORECASE)
_VOID = frozenset(("br", "hr", "img", "meta", "wbr"))
_HEADINGS = frozenset(("h1", "h2", "h3", "h4", "h5", "h6"))
_INDENTS = frozenset(("blockquote", "ol", "ul"))
_TAGS = frozenset("a b body code div em head html i li p span strong u".split()) | _VOID | _HEADINGS | _INDENTS
_MOST_NESTED = 40
_MOST_INDENTED = 6
_ATTRS = {name: re.compile(value, re.IGNORECASE | re.DOTALL) for name, value in {
  **dict.fromkeys(("alt", "charset", "cite", "class", "id", "lang", "rel", "src", "target"), ".*"),
  "clear": "all|left|right|both", "dir": "ltr|auto",
  **dict.fromkeys(("height", "width"), r"\d{1,3}"),  # of pictures; no other tag here heeds them
}.items()}
_FONT = (r"(?:arial|helvetica|\"?helvetica neue\"?|verdana|tahoma|calibri|georgia|\"?segoe ui\"?|roboto"
         r"|\"?times new roman\"?|\"?courier new\"?|sans-serif|serif|monospace|system-ui|-apple-system)")
_STYLE = re.compile(
  rf"font-family:{_FONT}(?:, ?{_FONT}){{0,7}}|font-weight:(?:normal|bold)"
  r"|font-style:(?:normal|italic)|text-decoration:(?:none|underline)", re.IGNORECASE)
# How Gmail itself indents what a reply quotes.
_QUOTE_STYLE = re.compile(
  r"margin:0(?:px)? 0(?:px)? 0(?:px)? 0?\.8ex|padding-left:1ex"
  r"|border-left:1px (?:#ccc solid|solid (?:#ccc|rgb\(204, ?204, ?204\)))", re.IGNORECASE)
# As many spaces that a browser keeps, with no ordinary one to break the line
# at, push the next words out of view.
_MOST_KEPT_SPACES = 20


def _reads_as_written(html: str) -> bool:
  if len(html) > _HTML_CHARS:
    return False
  at = doctype.end() if (doctype := _DOCTYPE.match(html)) else 0
  open_tags: list[str] = []
  texts: list[str] = []
  while at < len(html):
    if html[at] != "<":
      end = html.find("<", at)
      end = len(html) if end < 0 else end
      texts.append(html[at:end])
      at = end
      continue
    tag = _TAG.match(html, at)
    if tag is None or (name := tag["name"].lower()) not in _TAGS:
      return False
    at = tag.end()
    if tag["end"]:
      if not open_tags or name != open_tags.pop() or tag["attrs"]:
        return False
      continue
    if not _harmless(name, _ATTR.findall(tag["attrs"])):
      return False
    if name in _VOID:
      continue
    if tag[0].endswith("/>"):
      return False  # a browser leaves it open
    if (name == "a" and "a" in open_tags) or (name in _HEADINGS and not _HEADINGS.isdisjoint(open_tags)):
      return False
    open_tags.append(name)
    if len(open_tags) > _MOST_NESTED or sum(tag in _INDENTS for tag in open_tags) > _MOST_INDENTED:
      return False
  return not open_tags and _reads_in_order(html_entities.unescape("".join(texts)))


def _reads_in_order(words: str) -> bool:
  """Whether nothing in the words themselves moves them: letters written right
  to left, which can change the order numbers are read in, or wide gaps."""
  if any(unicodedata.bidirectional(char) in ("R", "AL", "AN") for char in words):
    return False
  return all(sum(map(str.isspace, stretch)) < _MOST_KEPT_SPACES for stretch in re.split(r"[ \t\r\n\f]+", words))


def _harmless(tag: str, attrs: list[tuple[str, str]]) -> bool:
  names = [name.lower() for name, _ in attrs]
  if len(set(names)) < len(names):
    return False
  for name, value in zip(names, (value[1:-1] if value[:1] in ("'", '"') else value for _, value in attrs)):
    if name == "href":
      # A browser and ``_HtmlText`` could read an unfinished "&copy" apart.
      bare = re.sub(r"&#?\w+;", "", value)
      if html_entities.unescape(bare) != bare:
        return False
    elif name == "style":
      rules = [_one_spaced(rule) for rule in value.replace("&quot;", '"').split(";") if rule.strip()]
      if not all(_STYLE.fullmatch(rule) or (tag == "blockquote" and _QUOTE_STYLE.fullmatch(rule)) for rule in rules):
        return False
    elif not name.startswith("data-") and (name not in _ATTRS or not _ATTRS[name].fullmatch(value)):
      return False
  return True


def _one_spaced(rule: str) -> str:
  name, _, value = rule.partition(":")
  return f"{name.strip()}:{' '.join(value.replace(chr(39), chr(34)).split())}"


def _words(text: str) -> str:
  """What a text says, down to its marks, whatever its lines, quoted or not."""
  return re.sub(r"\s", "", re.sub(r"(?m)^[>\s]+", "", text))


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
