"""The address a Gmail draft goes out from.

Google's Gmail tools name no sender: they put the account's own address on
every draft they save, also on one the owner had set to another address. So
Möbius adds a ``from`` input to the two draft tools and, once Google has saved
the draft, sets its From line through the Gmail API with the connection's own
sign-in. ``update_draft`` keeps the sender a draft already had. An email then
goes out from that address by sending the draft (``send_message`` with its
``draftId``), which Google still holds for the owner's OK. The card that asks
for it names the draft's sender and files, which the call itself does not, and
a draft that changed while the card was open is not sent.

Agents an app started (a chat bridge answering other people, say) may send only
such a draft, and Möbius itself asks the owner first, with the whole email on
the card: what the owner approves is read from Gmail, not told by the agent, and
does not depend on whether Google would hold it.

Only an address the owner has set up and verified in Gmail ("Send mail as") is
accepted, so a mistake is refused before anything is saved.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import re
import secrets
import string
import unicodedata
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.utils import formataddr, parseaddr
from html.parser import HTMLParser
from urllib.parse import quote

import httpx

from app.connection_files import SentFile, owner_summary as files_summary, plain
from app.connection_managers import CallRefused, PreparedCall

log = logging.getLogger(__name__)

ASKS_BEFORE_APP_SENDS = True
FROM = "from"
DRAFT_TOOLS = ("create_draft", "update_draft")
_API = "https://gmail.googleapis.com"
_TIMEOUT = httpx.Timeout(30.0, read=120.0, write=240.0)
# Setting the sender gives up well before the agent's own time limit does
# (connectors._OWNER_WAIT_TOOL_TIMEOUT_SECONDS), or the agent might save the
# draft a second time.
_FINISH_SECONDS = 480
_MARKS = re.compile(f"[{re.escape(string.punctuation)}]")
_FROM_LINE = re.compile(rb"^from:[^\r\n]*(?:\r?\n[ \t][^\r\n]*)*", re.IGNORECASE | re.MULTILINE)
_INPUT = {
  "type": "string",
  "description": (
    "Optional. The address the email goes out from, one the owner has set up in Gmail under "
    "“Send mail as”. {default}To send from it, send the saved draft: `send_message` with its `draftId`."
  ),
}
_DEFAULTS = {
  "create_draft": "Without it, the account's own address. ",
  "update_draft": "Without it, the draft keeps the sender it has. ",
}
_SEND_NOTES = {
  "send_message": "It goes out from the account's own address. To use another of the owner's addresses, "
                  "save it with `create_draft` and `from`, then pass that `draftId` here.",
  "reply": "It goes out from the account's own address. To use another of the owner's addresses, save it "
           "with `create_draft`, `replyToMessageId` and `from`, then send that draft with `send_message`.",
  "forward": "It goes out from the account's own address; another cannot be chosen for a forward.",
}


_APP_CHAT_RULE = (
  "In an app's chat an email goes out only from a saved draft, once the owner has approved it as it is. "
  "Save it with `create_draft` (for a reply, with `replyToMessageId`), then call `send_message` with only its "
  "`draftId`: Möbius shows the owner the whole email and sends it when they allow it."
)
# The most of an email's text a card shows. The rest is counted on it, and a
# draft that changes after the card is not sent, so it can be read in Gmail.
_CARD_TEXT_CHARS = 12_000


def describe(name: str, tool: dict, *, app_chat: bool = False) -> dict:
  """``tool`` offering the sender, or saying how to choose it."""
  if (note := _APP_CHAT_RULE if app_chat and name in _SEND_NOTES else _SEND_NOTES.get(name)) is not None:
    return {**tool, "description": f"{str(tool.get('description') or '').strip()}\n\n{note}".strip()}
  schema = tool.get("inputSchema")
  if name not in DRAFT_TOOLS or not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
    return tool
  tool = copy.deepcopy(tool)
  tool["inputSchema"]["properties"][FROM] = {
    **_INPUT, "description": _INPUT["description"].format(default=_DEFAULTS[name]),
  }
  return tool


async def prepare(
  name: str, arguments: object, headers: dict[str, str], *, app_chat: bool = False,
) -> PreparedCall:
  if app_chat and name in _SEND_NOTES:
    draft_id = arguments.get("draftId") if isinstance(arguments, dict) else None
    if name != "send_message" or not isinstance(draft_id, str) or not draft_id.strip():
      raise CallRefused(_APP_CHAT_RULE)
    # Nothing else reaches Google, which would ignore it.
    return await _sending_draft({"draftId": draft_id}, headers, app_chat=True)
  if not isinstance(arguments, dict):
    return PreparedCall(arguments)
  if name not in DRAFT_TOOLS and name not in _SEND_NOTES:
    return PreparedCall(arguments)
  wanted = arguments.get(FROM)
  arguments = {key: value for key, value in arguments.items() if key != FROM}
  if name in _SEND_NOTES:
    # Google ignores both, so the email would go out other than was asked.
    if wanted:
      raise CallRefused(f"{name} takes no `{FROM}`. {_SEND_NOTES[name]}")
    if name == "send_message" and arguments.get("draftId") and arguments.get("attachments"):
      raise CallRefused(
        "A draft is sent as it is, without `attachments` given here. Add them to the draft first with "
        "`update_draft`, passing the files it already has again, then send it.",
      )
    if name == "send_message" and arguments.get("draftId"):
      return await _sending_draft(arguments, headers)
    return PreparedCall(arguments)
  if wanted:
    sender = await _own_address(wanted, headers)
  elif name == "update_draft" and arguments.get("draftId"):
    sender = await _current_sender(str(arguments["draftId"]), headers)
  else:
    sender = None
  if sender is None:
    return PreparedCall(arguments)

  async def finish(result: dict, headers: dict[str, str]) -> dict:
    return await _set_sender(result, sender, headers)

  return PreparedCall(arguments, finish=finish)


async def _sending_draft(
  arguments: dict, headers: dict[str, str], *, app_chat: bool = False,
) -> PreparedCall:
  """Sending a draft by its id, with its sender and files for the owner's card.
  In an app's chat the card shows the whole email, and Möbius asks for it.

  It is read before Google is asked, so a change after that is noticed: every
  save, also in Gmail itself, puts a new message in the draft.
  """
  draft_id = str(arguments["draftId"])
  try:
    async with _client(headers) as gmail:
      draft = await _json(gmail, "GET", _draft(draft_id), params={"format": "full"})
    message = draft["message"]
    approved = message["id"]
  except (httpx.HTTPError, ValueError, KeyError):
    log.warning("a draft could not be read for its approval card", exc_info=True)
    if app_chat:
      raise CallRefused(
        "Gmail did not show this draft, so the owner cannot approve it. Check its `draftId` and try again.",
      ) from None
    return PreparedCall(arguments, card=(
      "Möbius could not read this draft’s sender and files, and cannot tell if it changes. "
      "Check it in Gmail before you allow it.  "
    ))
  sender = parseaddr(_from_line(draft) or "")[1]
  lines = [f"**From:** {plain(sender)}  "] if sender else []
  payload = message.get("payload") or {}
  if app_chat:
    lines += _header_lines(payload)
  if files := files_summary(_files(payload)):
    lines.append(files)
  if app_chat:
    lines += ["", *_text_lines(payload)]

  async def recheck(headers: dict[str, str]) -> None:
    try:
      async with _client(headers) as gmail:
        now = (await _json(gmail, "GET", _draft(draft_id), params={"format": "minimal"}))["message"]["id"]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
      log.warning("an approved draft could not be read again", exc_info=True)
      raise CallRefused(
        "The owner allowed it, but Gmail did not confirm that the draft is still the one they approved. "
        "Tell them it was not sent. Check that it is still there, then call send_message again; it asks them again.",
      ) from exc
    if now != approved:
      raise CallRefused(
        "The owner allowed it, but the draft changed after it was read for their approval. Tell them it was "
        "not sent. If the change is wanted, call send_message again; it asks them about the draft as it is now.",
      )

  return PreparedCall(
    arguments, card="\n".join(lines), recheck=recheck, ask="Send this email?" if app_chat else "",
  )


def _header_lines(payload: dict) -> list[str]:
  """Everyone the email reaches and its subject, for the owner's card."""
  lines = []
  for name in ("Reply-To", "To", "Cc", "Bcc", "Subject"):
    for header in payload.get("headers") or []:
      if str(header.get("name")).casefold() == name.casefold() and str(header.get("value") or "").strip():
        lines.append(f"**{name}:** {plain(_decoded(str(header['value'])))}  ")
  return lines


def _text_lines(payload: dict) -> list[str]:
  """The email's own text, for the owner's card."""
  texts: dict[str, list[str]] = {"text/plain": [], "text/html": []}
  unread = _collect_text(payload, texts)
  written = "\n".join(texts["text/plain"]).strip()
  shown = "\n".join(map(_html_text, texts["text/html"])).strip()
  lines = []
  if shown:
    lines += ["**Text**, without its formatting:  ", *_as_typed(shown)]
    # Most apps show the formatted version; one that says something else is
    # still sent, to people whose app shows plain text.
    if written and _letters(written) != _letters(shown):
      lines += ["", "**Plain-text version**, which says something else:  ", *_as_typed(written)]
  elif written:
    lines += ["**Text:**  ", *_as_typed(written)]
  elif not unread:
    lines.append("*The email has no text.*  ")
  if unread:
    lines += ["", "*Möbius could not read all of its text. Read it in Gmail before you allow it.*  "]
  return lines


def _collect_text(part: dict, texts: dict[str, list[str]]) -> bool:
  """Add the text shown as the email itself to ``texts``; whether any of it
  could not be read."""
  unread = False
  if part.get("filename"):
    return unread  # a file, perhaps an email with parts of its own
  for inner in part.get("parts") or []:
    unread = _collect_text(inner, texts) or unread
  kind = str(part.get("mimeType") or "").casefold()
  if part.get("parts") or kind not in texts or _is_unnamed_file(part):
    return unread
  body = part.get("body") or {}
  data = body.get("data")
  if not isinstance(data, str):
    return unread or bool(body.get("size"))
  try:
    # Gmail gives every text part as UTF-8, whatever the email itself uses.
    texts[kind].append(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8"))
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
    self.links: list[str] = []
    self.unseen = 0

  def handle_starttag(self, tag, attrs):
    if tag in self._UNSEEN:
      self.unseen += 1
    elif tag in self._BREAKS:
      self.out.append("\n")
    elif tag == "a":
      self.links.append(str(dict(attrs).get("href") or ""))
    elif tag == "img":
      self.out.append(f"[image: {dict(attrs).get('alt') or 'no description'}]")

  def handle_endtag(self, tag):
    if tag in self._UNSEEN:
      self.unseen = max(0, self.unseen - 1)
    elif tag in self._BREAKS:
      self.out.append("\n")
    elif tag == "a" and self.links and (link := self.links.pop()):
      self.out.append(f" <{link}>")

  def handle_data(self, data):
    if not self.unseen:
      self.out.append(re.sub(r"\s+", " ", data))


def _html_text(html: str) -> str:
  parser = _HtmlText()
  parser.feed(html)
  parser.close()
  text = "\n".join(line.strip() for line in "".join(parser.out).split("\n"))
  return re.sub(r"\n{3,}", "\n\n", text)


def _letters(text: str) -> str:
  """What a text says, without its links, marks and spacing."""
  return "".join(filter(str.isalnum, re.sub(r"<?(https?://|mailto:)[^\s<>]*>?", "", text))).casefold()


def _as_typed(text: str) -> list[str]:
  """``text`` as Markdown that shows it as it is: it cannot add formatting,
  links or lines of the card's own, nor reorder or hide its letters."""
  rest = len(text) - _CARD_TEXT_CHARS
  lines = []
  for line in text[:_CARD_TEXT_CHARS].splitlines():
    line = "".join(char for char in line.expandtabs(2) if unicodedata.category(char) not in ("Cf", "Cc"))
    indent = len(line) - len(line.lstrip())
    lines.append("\u00a0" * indent + _MARKS.sub(r"\\\g<0>", line.strip()) + "  " if line.strip() else "")
  if rest > 0:
    lines += ["", f"*{rest:,} more characters are not shown. Read the whole draft in Gmail before you allow it.*  "]
  return lines


def _decoded(value: str) -> str:
  try:
    return str(make_header(decode_header(value)))
  except (HeaderParseError, LookupError, UnicodeError):
    return value


def _files(part: dict) -> list[SentFile]:
  """The files in one part of an email and the parts inside it."""
  files = [file for inner in part.get("parts") or [] for file in _files(inner)]
  if (name := part.get("filename")) or _is_unnamed_file(part):
    name = name or "unnamed file"
    files.insert(0, SentFile(name, name, (part.get("body") or {}).get("size") or 0))
  return files


def _is_unnamed_file(part: dict) -> bool:
  """Whether a part without a file name is a file all the same: marked as an
  attachment, or not text that Gmail shows as the email itself."""
  disposition = next((
    str(header.get("value")) for header in part.get("headers") or []
    if str(header.get("name")).casefold() == "content-disposition"
  ), "")
  if disposition.partition(";")[0].strip().casefold() == "attachment":
    return True
  return not part.get("parts") and not str(part.get("mimeType") or "text/").startswith(("text/", "multipart/"))


async def _own_address(wanted: object, headers: dict[str, str]) -> str:
  """The From line for ``wanted``, one of the owner's verified addresses."""
  address = parseaddr(wanted)[1] if isinstance(wanted, str) else ""
  try:
    async with _client(headers) as gmail:
      listed = await _json(gmail, "GET", "/gmail/v1/users/me/settings/sendAs")
  except httpx.HTTPStatusError as exc:
    if exc.response.status_code == 403 and "insufficient" in exc.response.text.lower():  # not a rate limit
      raise CallRefused(
        "Choosing the sender needs the Gmail permission “Read”, which the owner can add in Settings › Google.",
      ) from exc
    raise CallRefused(f"Gmail did not list the owner's addresses ({exc.response.status_code}).") from exc
  except (httpx.HTTPError, ValueError) as exc:
    raise CallRefused("Gmail could not be reached to check the sender.") from exc
  aliases = [
    alias for alias in listed.get("sendAs") or []
    if alias.get("isPrimary") or alias.get("verificationStatus") == "accepted"
  ]
  own = next((a for a in aliases if a["sendAsEmail"].casefold() == address.casefold()), None)
  if own is None:
    raise CallRefused(
      f"{FROM} must be one of the owner's own verified Gmail addresses: "
      f"{', '.join(a['sendAsEmail'] for a in aliases)}.",
    )
  # Gmail shows the main address's name for an address that has none.
  main = next((a for a in aliases if a.get("isPrimary")), {})
  return _address_line(own.get("displayName") or main.get("displayName") or "", own["sendAsEmail"])


async def _current_sender(draft_id: str, headers: dict[str, str]) -> str | None:
  """The From line a draft has now, or None when there is no such draft, which
  Google's own tool then reports."""
  try:
    async with _client(headers) as gmail:
      return _from_line(await _json(gmail, "GET", _draft(draft_id), params={"format": "metadata"}))
  except (httpx.HTTPError, ValueError) as exc:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
      return None
    log.warning("a draft's sender could not be read before updating it", exc_info=True)
    raise CallRefused(
      f"Gmail did not say who the draft is from, and updating it could change that. Try again, or pass `{FROM}`.",
    ) from exc


async def _set_sender(result: dict, sender: str, headers: dict[str, str]) -> dict:
  """Put ``sender`` on the draft Google just saved; its result, brought up to date."""
  if result.get("isError"):
    return result
  draft = _saved_draft(result)
  address = parseaddr(sender)[1]
  try:
    if draft is None:
      raise ValueError("Google's result names no draft")
    async with asyncio.timeout(_FINISH_SECONDS), _client(headers) as gmail:
      saved = await _json(gmail, "GET", _draft(draft["id"]), params={"format": "metadata"})
      if not _is_from(saved, address):
        await _replace_from_line(gmail, draft["id"], sender)
        saved = await _json(gmail, "GET", _draft(draft["id"]), params={"format": "metadata"})
        if not _is_from(saved, address):
          raise ValueError("Gmail kept another sender")
  except (httpx.HTTPError, TimeoutError, ValueError, KeyError) as exc:
    log.warning("a saved draft's sender could not be set", exc_info=True)
    which = f"The draft was saved as {draft['id']}" if draft else "The draft was saved"
    status = f" (Gmail answered {exc.response.status_code})" if isinstance(exc, httpx.HTTPStatusError) else ""
    return {"isError": True, "content": [{"type": "text", "text": (
      f"{which}, but its sender could not be set to {address}{status}. It may go out from the account's "
      "own address. Do not create it again: retry with `update_draft` and `from`, passing any attachments again."
    )}]}
  updated = {**draft, "messageId": saved["message"]["id"], "sender": address}
  answer = {**result, "content": [{"type": "text", "text": json.dumps(updated)}]}
  if isinstance(result.get("structuredContent"), dict):
    answer["structuredContent"] = updated
  return answer


async def _replace_from_line(gmail: httpx.AsyncClient, draft_id: str, sender: str) -> None:
  """Save the draft again, the same to the byte but for its From line."""
  draft = await _json(gmail, "GET", _draft(draft_id), params={"format": "raw"})
  encoded = draft["message"]["raw"]
  raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
  email = _with_from_line(raw, sender)
  boundary = f"mobius-{secrets.token_hex(16)}"
  # The thread is not part of the email itself, so a reply names it again.
  about = json.dumps({"message": {"threadId": draft["message"]["threadId"]}})
  body = b"".join((
    f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n{about}\r\n".encode(),
    f"--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n".encode(), email,
    f"\r\n--{boundary}--\r\n".encode(),
  ))
  await _json(
    gmail, "PUT", f"/upload{_draft(draft_id)}", params={"uploadType": "multipart"}, content=body,
    headers={"content-type": f"multipart/related; boundary={boundary}"},
  )


def _with_from_line(raw: bytes, sender: str) -> bytes:
  end = re.search(rb"\r?\n\r?\n", raw)
  head, rest = (raw[:end.start()], raw[end.start():]) if end else (raw, b"")
  line = b"From: " + sender.encode("ascii")
  if _FROM_LINE.search(head):
    return _FROM_LINE.sub(lambda _: line, head, count=1) + rest
  return line + b"\r\n" + raw


def _from_line(draft: dict) -> str | None:
  """A draft's From line, as it can be written into an email again."""
  for header in (draft.get("message") or {}).get("payload", {}).get("headers") or []:
    if str(header.get("name")).casefold() == "from":
      name, address = parseaddr(str(header.get("value")))
      try:
        name = str(make_header(decode_header(name)))
      except (HeaderParseError, LookupError, UnicodeError):
        name = ""  # an encoding Python does not know: the address alone still names the sender
      return _address_line(name, address) if address else None
  return None


def _address_line(name: str, address: str) -> str:
  """``Name <address>`` for a header; a line break in either would start another header."""
  return formataddr(tuple("".join(filter(str.isprintable, part)) for part in (name, address)))


def _is_from(draft: dict, address: str) -> bool:
  return parseaddr(_from_line(draft) or "")[1].casefold() == address.casefold()


def _saved_draft(result: dict) -> dict | None:
  """The draft in a tool result: its structured form, or the JSON in its text."""
  candidates = [result.get("structuredContent")]
  for item in result.get("content") or []:
    if isinstance(item, dict) and isinstance(item.get("text"), str):
      try:
        candidates.append(json.loads(item["text"]))
      except ValueError:
        pass
  return next((c for c in candidates if isinstance(c, dict) and isinstance(c.get("id"), str)), None)


def _draft(draft_id: str) -> str:
  return f"/gmail/v1/users/me/drafts/{quote(draft_id, safe='')}"


def _client(headers: dict[str, str]) -> httpx.AsyncClient:
  return httpx.AsyncClient(
    base_url=_API, headers=headers, timeout=_TIMEOUT, follow_redirects=False, trust_env=False,
  )


async def _json(gmail: httpx.AsyncClient, method: str, path: str, **request) -> dict:
  response = await gmail.request(method, path, **request)
  response.raise_for_status()
  data = response.json()
  if not isinstance(data, dict):
    raise ValueError("Gmail's answer is not an object")
  return data
