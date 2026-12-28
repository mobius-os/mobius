"""Keep model-context data inside its platform-owned tagged carrier."""

from __future__ import annotations

import json
import re


def json_block_data(
  payload: object, *, ensure_ascii: bool = False, sort_keys: bool = False,
  separators: tuple[str, str] = (",", ":"),
) -> str:
  """Round-trip JSON without letting data forge markup or carrier boundaries.

  JSON quoting handles quotes and control characters, but leaves literal tags
  intact. JSON Unicode escapes keep <, > and & inert in the carrier while
  decoding to the original values (including keys), unlike HTML escaping.
  """
  return (
    json.dumps(payload, ensure_ascii=ensure_ascii, sort_keys=sort_keys, separators=separators)
    .replace("<", "\\u003c")
    .replace(">", "\\u003e")
    .replace("&", "\\u0026")
  )


# Letters from other scripts that read as Latin ones in a tag name. Only used
# to find a look-alike tag; the text itself is never rewritten through it.
_LOOKALIKES = str.maketrans({
  # Cyrillic
  "а": "a", "с": "c", "е": "e", "һ": "h", "і": "i", "ј": "j", "к": "k",
  "м": "m", "о": "o", "р": "p", "ԛ": "q", "ѕ": "s", "т": "t", "у": "y",
  "х": "x", "ԁ": "d", "ԍ": "g", "ӏ": "l", "ɡ": "g", "ν": "v",
  "А": "a", "В": "b", "С": "c", "Е": "e", "Н": "h", "І": "i", "Ј": "j",
  "К": "k", "М": "m", "О": "o", "Р": "p", "Ѕ": "s", "Т": "t", "Х": "x",
  # Greek
  "α": "a", "ε": "e", "ι": "i", "κ": "k", "ο": "o", "ρ": "p", "τ": "t",
  "υ": "u", "χ": "x", "Α": "a", "Β": "b", "Ε": "e", "Ι": "i", "Κ": "k",
  "Μ": "m", "Ν": "n", "Ο": "o", "Ρ": "p", "Τ": "t", "Χ": "x",
  # Armenian
  "օ": "o", "ս": "u", "ց": "g", "հ": "h", "ո": "n", "զ": "q",
  # Small capitals and other Latin look-alikes
  "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g",
  "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n",
  "ᴏ": "o", "ᴘ": "p", "ʀ": "r", "ꜱ": "s", "ᴛ": "t", "ᴜ": "u", "ᴠ": "v",
  "ᴡ": "w", "ʏ": "y", "ᴢ": "z", "ı": "i",
  # Angle-bracket look-alikes
  "˂": "<", "˃": ">", "‹": "<", "›": ">", "〈": "<", "〉": ">", "⟨": "<",
  "⟩": ">", "❮": "<", "❯": ">", "ᐸ": "<", "ᐳ": ">",
})


def _normalised(text: str) -> tuple[str, list[int]]:
  """A copy of ``text`` for finding tags (NFKC, invisible format characters
  dropped, look-alike letters folded) and, per character of the copy, the
  index of the original character it came from."""
  import unicodedata
  out: list[str] = []
  origin: list[int] = []
  for index, char in enumerate(text):
    if unicodedata.category(char) == "Cf":
      continue
    for piece in unicodedata.normalize("NFKC", char).translate(_LOOKALIKES):
      if unicodedata.category(piece) == "Cf":
        continue
      out.append(piece)
      origin.append(index)
  return "".join(out), origin


def as_block_data(text: str, tag: str) -> str:
  """Neutralize ``<tag>`` and ``</tag>`` inside text recalled into that block.

  Recalled text — model output above all — could hold a literal closing tag
  that ends the block early and lets the rest read as prose outside it. The
  match tolerates case and stray whitespace (``</ Side_Questions >``) because
  a model reading the prompt would, and look-alikes a model would read the
  same way: fullwidth brackets, invisible characters inside the tag, and
  letters from other scripts that look Latin. Only the opening bracket of a
  match changes (to ``&lt;``), so every other character — code, markup,
  markdown, text in any script — reaches the agent intact.
  """
  pattern = re.compile(rf"<\s*/?\s*{re.escape(tag)}\b", re.IGNORECASE)
  if text.isascii():
    return pattern.sub(lambda match: "&lt;" + match.group(0)[1:], text)
  copy, origin = _normalised(text)
  openers = sorted({origin[match.start()] for match in pattern.finditer(copy)}, reverse=True)
  for index in openers:
    text = text[:index] + "&lt;" + text[index + 1:]
  return text
