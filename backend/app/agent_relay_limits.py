"""What one relayed model request may ask of a guest's login.

The host runs the guest's agent and sends its model requests to the guest's
Möbius (``routes/agent_relay``). A host that does not run Möbius's code can
send any body, so the guest's side confines it again: the model is one the
guest can use, and the output ceiling and the cost counted against the
ticket's token budget (``agent_relay.TICKET_MAX_TOKENS``) come from the
request, not from the host's word. A request that names no output limit is
given the ceiling, so what is counted is what the provider may produce.
What is counted here is a reservation, from what the body shows; input it does
not show is charged afterwards from the provider's own usage figure
(``agent_relay_usage``).
"""

from __future__ import annotations

import base64
import binascii
import json
import re

from app import agent_gateway

# Largest output one request may ask for: the most an honest agent asks of any
# current model, so an honest request is never cut. A larger ask is lowered to
# it; the provider's own limit still applies below it.
MAX_OUTPUT_TOKENS = 64_000
# A request's input is counted from its size, as a cheap upper-ish bound on its
# tokens: the guest's Möbius cannot see how many the provider will bill.
BYTES_PER_TOKEN = 4
# Output counted for a Responses request that names no limit where the
# provider takes none (the ChatGPT login's Codex backend): nothing caps it
# below the model's own maximum, 128,000 tokens for OpenAI's largest.
UNCAPPED_OUTPUT_TOKENS = 128_000
# An inline image costs the provider about this many tokens however large its
# encoding is (Anthropic resizes to about 1,600), and an agent sends the same
# screenshot again with every request, so its bytes are not counted.
MEDIA_TOKENS = 2_000
# A PDF is read as the text of each page plus an image of it. Anthropic puts
# the text at about 1,500 to 3,000 tokens a page and the image at up to about
# 1,600 more (platform.claude.com/docs/en/build-with-claude/pdf-support), so
# 5,000 covers a page. The provider takes at most 600 pages.
PDF_PAGE_TOKENS = 5_000
MAX_PDF_PAGES = 600
# Pages are counted from the page objects in the file. A file can hide them in
# compressed object streams, so its size sets a floor: no honest PDF packs
# more pages than this many bytes apiece.
PDF_BYTES_PER_PAGE = 20_000
_PDF_PAGE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
# Searches a provider-run web search tool may make in one request, each one
# another model call that gets its own output limit (Anthropic's ``max_tokens``
# applies to each call, not to the sum). A request that sets none gets the
# default and one that sets more is lowered to the ceiling, which stays above
# the 8 an honest agent asks for.
DEFAULT_SEARCHES = 5
MAX_SEARCHES = 10
# Endpoints that generate text. Counting tokens or searching has no output.
GENERATING = frozenset({"v1/messages", "v1/responses"})
OUTPUT_FIELD = {"anthropic": "max_tokens", "responses": "max_output_tokens"}
# Request fields that have OpenAI read context it already holds. Its size is not
# in the body, so it cannot be reserved for, and a reply the host hangs up on
# never reports it. An agent over this relay sends its whole context each time.
STORED_CONTEXT_FIELDS = ("previous_response_id", "conversation", "prompt")


def _allowed_model(provider: str, model: object, data_dir: str) -> str:
  """The model a request runs on: its own when the guest can use it, else the
  guest's own default, so a host cannot pick the guest's priciest model."""
  from app import providers

  if isinstance(model, str) and model in providers.known_model_ids(provider):
    return model
  chosen = providers.effective_agent_settings(data_dir, None, provider)["model"]
  chosen = chosen or providers.DEFAULT_BACKGROUND_MODELS.get(provider)
  if not chosen:
    raise agent_gateway.GatewayError(403, "That model is not available through this relay.")
  return chosen


def _output_tokens(provider: str, path: str, body: dict, output_limit: bool) -> int:
  """The output a request may use. A request that names none (Codex sends
  none) or too much is given the ceiling in ``body`` when the provider takes
  an output limit, so what is counted is what it can produce. Where it takes
  none, a request naming none is counted at what the model may produce."""
  if path not in GENERATING:
    return 0
  field = OUTPUT_FIELD[agent_gateway.WIRE[provider]]
  asked = body.get(field)
  if asked is None:
    if not output_limit:
      return UNCAPPED_OUTPUT_TOKENS
    body[field] = MAX_OUTPUT_TOKENS
    return MAX_OUTPUT_TOKENS
  if isinstance(asked, bool) or not isinstance(asked, int) or asked < 1:
    raise agent_gateway.GatewayError(400, f"{field} must be a positive whole number.")
  if asked > MAX_OUTPUT_TOKENS:
    body[field] = MAX_OUTPUT_TOKENS
  return min(asked, MAX_OUTPUT_TOKENS)


def _searches(provider: str, path: str, body: dict) -> int:
  """The model calls beyond the first that provider-run web search may add to
  this request, bounding each search tool's ``max_uses`` in ``body``. Only
  Anthropic's tool takes the bound; OpenAI's output limit covers the whole
  response, searches included."""
  if path not in GENERATING or agent_gateway.WIRE[provider] != "anthropic":
    return 0
  total = 0
  for tool in body.get("tools") or ():
    if not agent_gateway.is_provider_web(tool):
      continue
    asked = tool.get("max_uses")
    valid = isinstance(asked, int) and not isinstance(asked, bool) and asked >= 1
    tool["max_uses"] = min(asked, MAX_SEARCHES) if valid else DEFAULT_SEARCHES
    total += tool["max_uses"]
  return total


def _is_item_reference(item: object) -> bool:
  """Whether an input item only names one the provider stored. Its type is
  optional, so it may be no more than the item's id."""
  return (
    isinstance(item, dict) and "id" in item and set(item) <= {"id", "type"}
    and item.get("type") in (None, "item_reference")
  )


def _refuse_stored_context(body: dict) -> None:
  """Refuse a Responses request that names a stored response chain,
  conversation, prompt or input item instead of sending it."""
  items = body.get("input") if isinstance(body.get("input"), list) else ()
  if (
    any(body.get(field) is not None for field in STORED_CONTEXT_FIELDS)
    or any(_is_item_reference(item) for item in items)
  ):
    raise agent_gateway.GatewayError(
      403, "Context stored at the provider must be sent in the request itself.",
    )


def _media(node: object) -> list[tuple[str, str]]:
  """The inline base64 images and files in a request body, each as its media
  type and its encoding."""
  found, stack = [], [node]
  while stack:
    value = stack.pop()
    if isinstance(value, list):
      stack.extend(value)
    elif isinstance(value, dict):
      stack.extend(value.values())
      found.extend(_inline_media(value))
  return found


def _inline_media(block: dict) -> list[tuple[str, str]]:
  """What one content block carries inline: Anthropic's ``base64`` source, or
  Responses' ``data:`` image and file values."""
  inline = []
  if block.get("type") == "base64":
    inline.append((str(block.get("media_type") or ""), block.get("data")))
  for field in ("image_url", "file_data"):
    value = block.get(field)
    if isinstance(value, str):
      head, _, data = value.partition(",") if value.startswith("data:") else ("", "", value)
      inline.append((head.removeprefix("data:").partition(";")[0], data))
  # A short encoding is counted as text, but a PDF's pages are not its bytes.
  return [
    (kind, data) for kind, data in inline
    if isinstance(data, str) and (len(data) > MEDIA_TOKENS or kind == "application/pdf")
  ]


def _pdf_tokens(encoded: str) -> int:
  """What a PDF costs: a page is counted by its page objects, or by the file's
  size when that says more."""
  try:
    document = base64.b64decode(encoded)
  except (binascii.Error, ValueError):
    document = b"\0" * (len(encoded) * 3 // 4)
  pages = max(len(_PDF_PAGE.findall(document)), len(document) // PDF_BYTES_PER_PAGE, 1)
  return min(pages, MAX_PDF_PAGES) * PDF_PAGE_TOKENS


def _media_tokens(kind: str, encoded: str) -> int:
  """What one inline file costs the provider: images and pages at their own
  rate, anything else by its decoded size as text."""
  if kind.startswith("image/"):
    return MEDIA_TOKENS
  if kind == "application/pdf":
    return _pdf_tokens(encoded)
  return len(encoded) * 3 // 4 // BYTES_PER_TOKEN


def _input_tokens(body: dict, raw: bytes) -> int:
  media = _media(body)
  text_bytes = len(raw) - sum(len(data) for _kind, data in media)
  return text_bytes // BYTES_PER_TOKEN + sum(_media_tokens(*item) for item in media)


def confine_request(
  provider: str, path: str, raw: bytes, *, data_dir: str, output_limit: bool = True,
) -> tuple[bytes, int]:
  """The body to send on, and the tokens it counts against its ticket.
  ``raw`` is a JSON object already cut to what a confined agent may ask
  (``agent_gateway.filter_body``). ``output_limit`` is whether the provider
  takes an output limit (``agent_gateway.Upstream.takes_output_limit``)."""
  body = json.loads(raw)
  if agent_gateway.WIRE[provider] == "responses":
    _refuse_stored_context(body)
  if "model" in body:
    body["model"] = _allowed_model(provider, body["model"], data_dir)
  searches = _searches(provider, path, body)
  output = _output_tokens(provider, path, body, output_limit)
  return json.dumps(body).encode(), _input_tokens(body, raw) + output * (1 + searches)
