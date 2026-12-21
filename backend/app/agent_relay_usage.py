"""What the provider says one relayed model request used.

The guest's Möbius reserves a request's tokens before it goes out
(``agent_relay_limits``), from what the body shows. Some input is not in the
body: web search results, PDF pages, and what a stored OpenAI response chain or
file reference expands to. Only the provider's own reply says what that came to,
so a ``UsageMeter`` reads the usage out of the reply as it passes through, and
the route charges the ticket the difference (``routes/agent_relay``).

The meter only reads: the bytes it is fed are the bytes the client gets.
"""

from __future__ import annotations

import json

# The most of one event line or one JSON reply kept to be read. A larger one is
# not read, so the request keeps its reservation: usage events are small, and a
# provider reply this large would be a stream of output, not a usage report.
MAX_READ_BYTES = 8 * 1024 * 1024
# Usage fields that are input. Anthropic reports cache writes and reads apart
# from ``input_tokens``; OpenAI's ``input_tokens`` already includes its cached
# tokens, so it has no such fields.
INPUT_FIELDS = {
  "anthropic": ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"),
  "responses": ("input_tokens",),
}
OUTPUT_FIELD = "output_tokens"


def _usage_of(event: object) -> dict | None:
  """The usage block of one reply or stream event: at the top of a whole reply
  and of Anthropic's ``message_delta``, in its ``message_start``'s message, and
  in the ``response`` of OpenAI's ``response.completed``."""
  if not isinstance(event, dict):
    return None
  for holder in (event, event.get("message"), event.get("response")):
    usage = holder.get("usage") if isinstance(holder, dict) else None
    if isinstance(usage, dict):
      return usage
  return None


class UsageMeter:
  """Reads the usage a provider reply reports, for one wire (``anthropic`` or
  ``responses``), from its stream of server-sent events or its one JSON body."""

  def __init__(self, wire: str) -> None:
    self._fields = INPUT_FIELDS[wire] + (OUTPUT_FIELD,)
    self._seen: dict[str, int] = {}
    self._streaming = False
    self._reading = False
    self._line = bytearray()
    self._skipping = False
    self._whole = bytearray()

  def begin(self, status: int, content_type: str | None) -> None:
    """Start reading a reply. Only a successful one reports usage."""
    self._reading = 200 <= status < 300
    self._streaming = "text/event-stream" in (content_type or "")

  def feed(self, chunk: bytes) -> None:
    if not self._reading:
      return
    if self._streaming:
      self._feed_events(chunk)
    elif len(self._whole) <= MAX_READ_BYTES:
      self._whole += chunk

  def tokens(self) -> int | None:
    """The tokens the reply reported so far, or None when it reported none.
    Called once the reply has ended, off the event loop: it parses a whole JSON
    reply. A reply that ends early still gives the usage it had sent, a floor
    on what the provider billed."""
    if self._reading and not self._streaming and len(self._whole) <= MAX_READ_BYTES:
      self._take(self._whole)
    if self._streaming and self._line:
      self._take_line(bytes(self._line))
    if not self._seen:
      return None
    return sum(self._seen.get(name, 0) for name in self._fields)

  def _feed_events(self, chunk: bytes) -> None:
    """Pick the usage events out of server-sent events that arrive in
    arbitrary pieces; the lines that carry no usage are not parsed."""
    if self._skipping:
      # The rest of a line too long to read ends at its newline.
      _dropped, newline, chunk = chunk.partition(b"\n")
      if not newline:
        return
      self._skipping = False
    *lines, rest = (bytes(self._line) + chunk).split(b"\n")
    self._line.clear()
    for line in lines:
      self._take_line(line)
    if len(rest) > MAX_READ_BYTES:
      self._skipping = True
    else:
      self._line += rest

  def _take_line(self, line: bytes) -> None:
    line = line.rstrip(b"\r")
    if not line.startswith(b"data:") or b'"usage"' not in line:
      return
    self._take(line[len(b"data:"):])

  def _take(self, text: bytes | bytearray) -> None:
    """Keep the largest value seen of each usage field. Provider counts only
    grow within a reply (Anthropic's are cumulative), and a later event that
    omits or zeroes a field must not lower what an earlier one said."""
    try:
      usage = _usage_of(json.loads(text))
    except ValueError:
      return
    for name in self._fields:
      value = (usage or {}).get(name)
      if isinstance(value, int) and not isinstance(value, bool) and value > self._seen.get(name, 0):
        self._seen[name] = value
