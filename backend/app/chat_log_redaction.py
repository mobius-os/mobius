"""Server-side structural redaction for the gated chat-log read API.

Capability B (design §2). A same-origin mini-app holds the owner JWT,
so this is NOT a sandbox — it is the enforceable half of the consent
model: the gated `/api/chat-logs` surface hands an app a *whitelisted,
structurally redacted* view of a chat, never the raw row. The owner-only
`/api/chats/*` routes keep the raw data.

Pure functions, no I/O, so the route stays thin and this is trivially
unit-testable. The design is a WHITELIST, not a blacklist: we copy out
only the fields a summary consumer needs ({role, text}) and drop
everything else by construction. That makes it safe-by-default as the
message shape grows — a new block type or a new augmentation field is
stripped because it isn't on the keep-list, not because someone
remembered to add it to a deny-list.

What gets stripped, and why each matters (design §2 "Redaction"):
  - tool_use / tool_result / `tool` blocks — carry command output, file
    contents, API responses; the richest leak surface.
  - `thinking` blocks — model chain-of-thought, may quote secrets.
  - `question` / `error` blocks — AskUserQuestion option text + raw
    error strings (often include paths/tokens). A card's closing `message`
    is reply prose and is kept like a text block.
  - attachment and media metadata — filenames, paths, mime.
  - hidden + pending messages — internal answer-delivery + not-yet-run
    queue; never part of the visible conversation.
  - the upload-metadata / absolute-fs-path augmentation appended to
    user content before storage (see chats_stream._content_with_uploads:
    the `[Files in this session: - name → /data/...]` block). The UI only
    hides it at render; here we cut it from the stored string.
  - chat titles — derived from the first user message, so they can carry
    the same secrets the body does. The list endpoint scrubs them.

Then a secret-scrub regex runs over the surviving text. Framing
(design §2): `summary` is "reduced exposure," not "safe" — a regex
cannot catch a pasted document, an encoded value, or private prose. The
caps + pagination bound how much survives per response.
"""

from __future__ import annotations

import re
from typing import Callable, NamedTuple

from app.continuations import (
  SIDE_QUESTION_LABEL,
  SIDE_QUESTION_MESSAGE_KIND,
  continuation_actor_label,
  is_continuation_message,
)
from app.chat_message_content import strip_upload_augmentation
from app.secure_inputs import redact_reveal_markers

# Per-excerpt char cap for the list view, and per-message char cap for
# the single-chat view. Excerpts are a teaser; full-message bodies in
# the detail view are longer but still bounded so one giant pasted blob
# can't blow up a response. Tuned conservatively until a real consumer
# sets its need (design §2 "Tune to the consumer").
EXCERPT_CHARS = 280
MESSAGE_CHARS = 2000

# Per-response message cap for the single-chat view — newest-first slice
# so a 5000-turn chat returns a bounded page, not the whole transcript.
MAX_MESSAGES_PER_CHAT = 200


def _join_text_parts(parts: list[str]) -> str:
  out = ""
  for content in parts:
    if not content:
      continue
    if not out:
      out = content
    elif out[-1].isspace() or content[0].isspace():
      out += content
    else:
      out += "\n\n" + content
  return out


# A secret-bearing assignment name: any short prefix (STRIPE_, stripe-, or a
# camelCase stripe) before a secret stem. The stem must be followed by the
# assignment, so primary_key, max_tokens and secretary stay untouched. The name
# starts where an identifier starts and its prefix is bounded, so each
# character is scanned a bounded number of times; a nested quantifier, or a
# start at every hyphen, would rescan long hyphenated runs. The browser's
# diagnostic redactor uses the same names (SECRET_NAMES in
# frontend/src/lib/diagnosticRedaction.js), and test_chat_log_redaction keeps
# the two identical so a new name lands in both.
SECRET_NAME_PATTERN = (
  r"(?<![a-z0-9_-])[a-z0-9_-]{0,64}?(?:access[_-]?key[_-]?id|secret[_-]?access[_-]?key"
  r"|api[_-]?key|client[_-]?secret|access[_-]?token|refresh[_-]?token"
  r"|auth[_-]?token|private[_-]?key|secret[_-]?key|signing[_-]?key"
  r"|token|password|passwd|pwd|secret)"
)

# key=value / key: value, with the key optionally quoted as in JSON. A quoted
# value ends at its closing quote so neighbouring JSON fields survive; an
# unquoted value runs to the next whitespace.
_SECRET_ASSIGNMENT = re.compile(
  rf"""(?i)(["']?)({SECRET_NAME_PATTERN})\1(\s*[:=]\s*)("[^"\r\n]*"|'[^'\r\n]*'|\S+)"""
)


def _redact_assignment(match: re.Match[str]) -> str:
  quote, name, separator, value = match.groups()
  value_quote = value[0] if value[0] in "\"'" else ""
  return f"{quote}{name}{quote}{separator}{value_quote}[redacted]{value_quote}"


# Secret-scrub patterns. These catch SHAPES, not a fixed key list, so a
# new provider's token format is covered as long as it rhymes with one
# of these. Ordered longest/most-specific first so e.g. a JWT isn't
# half-eaten by the generic long-token rule. The replacement keeps the
# label so a reader knows something was removed (observability) without
# leaking the value.
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]]] = [
  # JWTs: three base64url segments separated by dots. The Möbius owner
  # token itself is one of these — the single most important thing to
  # never echo back to an app.
  (re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b"),
   "[redacted-jwt]"),
  # Provider key prefixes (Anthropic sk-ant-, OpenAI sk-, GitHub ghp_/
  # gho_, Google AIza, Slack xox*, Stripe sk_live/rk_live). The trailing
  # run is the secret body.
  (re.compile(r"\b(?:sk-ant-|sk-|rk_live_|sk_live_|ghp_|gho_|ghu_|ghs_|xox[abprs]-|AIza)[A-Za-z0-9_-]{8,}\b"),
   "[redacted-key]"),
  # Bearer tokens in pasted headers/curl: `Authorization: Bearer <tok>`.
  (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._-]{12,}"),
   r"\1 [redacted-token]"),
  # key=value / key: value assignments whose key names a secret.
  (_SECRET_ASSIGNMENT, _redact_assignment),
  # Generic high-entropy long token: 32+ chars of base64url/hex with no
  # whitespace. Last so the labelled rules above win on overlap. Bounded
  # length keeps it from eating an entire pasted paragraph that happens
  # to be one long word.
  (re.compile(r"\b[A-Za-z0-9_+/=-]{32,80}\b"),
   "[redacted-token]"),
]


def scrub_secrets(text: str) -> str:
  """Replaces key/token/JWT-shaped substrings with labelled markers.

  Best-effort "reduced exposure," not a guarantee — see module docstring.
  Applied to every surviving text fragment before it leaves the server.
  """
  if not text:
    return text
  text = redact_reveal_markers(text)
  for pattern, repl in _SECRET_PATTERNS:
    text = pattern.sub(repl, text)
  return text


def _assistant_text(blocks: list, content: str) -> str:
  """Concatenates ONLY the assistant's prose: text blocks and card messages.

  Whitelist by construction: tool / thinking / error blocks and a question
  card's prompts and options are dropped; only the closing `message` a card
  carries counts, because it is the reply prose shown above the card. Falls
  back to the message-level `content` string (which `build_assistant_message`
  fills from the same prose) when `blocks` is absent — legacy rows predate
  the blocks shape.
  """
  if blocks:
    parts = [
      b.get("content", "") if b.get("type") == "text" else b.get("message")
      for b in blocks
      if isinstance(b, dict) and (
        b.get("type") == "text"
        or (b.get("type") == "question" and isinstance(b.get("message"), str))
      )
    ]
    return _join_text_parts(parts)
  return content or ""


def redact_message(msg: dict) -> dict | None:
  """Reduces one stored message to its whitelisted {role, text} form.

  Returns None when the message must be dropped entirely:
    - hidden user messages (answer-delivery internals),
    - any message whose surviving text is empty after stripping (a turn
      that was pure tool calls leaves nothing a summary should show).

  The output carries no blocks, no attachments, no ts, no timezone, no
  viewport — only the two whitelisted fields, each text-scrubbed.
  """
  if not isinstance(msg, dict):
    return None
  if msg.get("hidden"):
    return None
  if is_continuation_message(msg):
    return {
      "role": "system",
      "text": f"{continuation_actor_label(msg)}.",
    }
  role = msg.get("role")
  if msg.get("kind") == SIDE_QUESTION_MESSAGE_KIND:
    # Kept /btw answers ride the user slot but are not the owner's words.
    role = "system"
    text = f"{SIDE_QUESTION_LABEL}: {msg.get('content', '') or ''}"
  elif role == "assistant":
    text = _assistant_text(msg.get("blocks") or [], msg.get("content", ""))
  else:
    # User (or any non-assistant) message: strip the fs-path
    # augmentation, then scrub. Attachments / timezone / viewport on the
    # source dict are simply not copied.
    text = strip_upload_augmentation(msg.get("content", "") or "")
  text = scrub_secrets(text).strip()
  if not text:
    return None
  red = {"role": role or "user", "text": text}
  if (role or "user") == "user":
    # Who wrote a user row the owner did not: a shared chat's guest
    # ("@alice (guest)"), an app, a shared browser's guest. Owner rows carry
    # nothing, so a reader never files another person's words as hers.
    author = _not_owner_author(msg)
    if author:
      red["author"] = author
  return red


def _not_owner_author(msg: dict) -> str | None:
  from app.chat_authors import speech_label
  label = speech_label(msg)
  if label:
    return label
  if msg.get("_initiated_by_app_id") is not None:
    return "an app"
  if msg.get("_browser_grant_id") is not None:
    return "a guest in a shared browser"
  return None


def redact_messages(messages, *, newest: int = MAX_MESSAGES_PER_CHAT,
                     char_cap: int = MESSAGE_CHARS) -> list[dict]:
  """Whitelisted, capped, newest-`newest` redacted view of a transcript.

  Drops the same blocks/hidden/pending material `redact_message`
  drops, truncates each surviving text to `char_cap`, and returns at
  most `newest` messages (the tail — most-recent — slice). The cap is a
  structural bound so one chat can't return an unbounded body even at
  `summary` tier. ``messages`` is any reversible sequence; it is read from
  the newest end and only until the cap is reached.
  """
  out: list[dict] = []
  for msg in reversed(messages):
    red = redact_message(msg)
    if red is None:
      continue
    if len(red["text"]) > char_cap:
      red["text"] = red["text"][:char_cap] + "…"
    out.append(red)
    if newest and len(out) >= newest:
      break
  out.reverse()
  return out


class ListPreview(NamedTuple):
  """The list view's per-chat summary fields."""

  message_count: int
  excerpt: str


def list_preview(messages, *, char_cap: int = EXCERPT_CHARS) -> ListPreview:
  """Visible-message count and excerpt from ONE pass over a transcript.

  ``message_count`` counts the same whitelist `redact_messages` keeps, so it
  matches what a detail fetch would return (modulo the newest cap). The
  excerpt is the FIRST surviving text (chronological), so it reads like the
  start of the conversation, scrubbed and truncated; empty when nothing
  survives. One pass matters: the list pages through every chat, and each
  extra walk re-reads and re-decodes a whole transcript.
  """
  count = 0
  excerpt = None
  for msg in messages or []:
    red = redact_message(msg)
    if red is None:
      continue
    count += 1
    if excerpt is None:
      text = red["text"]
      excerpt = text[:char_cap] + "…" if len(text) > char_cap else text
  return ListPreview(count, excerpt or "")
