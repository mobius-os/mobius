"""What one relayed model request may ask of a guest's login.

The host runs the guest's agent and sends its model requests to the guest's
Möbius (``routes/agent_relay``). A host that does not run Möbius's code can
send any body, so the guest's side confines it again: the model is one the
guest can use, and the output ceiling and the cost counted against the
ticket's token budget (``agent_relay.TICKET_MAX_TOKENS``) come from the
request, not from the host's word.
"""

from __future__ import annotations

import json

from app import agent_gateway

# Largest output one request may ask for: the most an honest agent asks of any
# current model, so an honest request is never cut. A larger ask is lowered to
# it; the provider's own limit still applies below it.
MAX_OUTPUT_TOKENS = 64_000
# A request's input is counted from its size, as a cheap upper-ish bound on its
# tokens: the guest's Möbius cannot see how many the provider will bill.
BYTES_PER_TOKEN = 4
# An inline image or file costs the provider about this many tokens however
# large its encoding is, and an agent sends the same screenshot again with
# every request, so its bytes are not counted.
MEDIA_TOKENS = 2_000
# Endpoints that generate text. Counting tokens or searching has no output.
GENERATING = frozenset({"v1/messages", "v1/responses"})
OUTPUT_FIELD = {"anthropic": "max_tokens", "responses": "max_output_tokens"}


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


def _output_tokens(provider: str, path: str, body: dict) -> int:
  """The output a request may use, lowering an excessive ask in ``body``.
  A request that names none is counted at the ceiling, as nothing else bounds
  it (Codex sends none)."""
  if path not in GENERATING:
    return 0
  field = OUTPUT_FIELD[agent_gateway.WIRE[provider]]
  asked = body.get(field)
  if asked is None:
    return MAX_OUTPUT_TOKENS
  if isinstance(asked, bool) or not isinstance(asked, int) or asked < 1:
    raise agent_gateway.GatewayError(400, f"{field} must be a positive whole number.")
  if asked > MAX_OUTPUT_TOKENS:
    body[field] = MAX_OUTPUT_TOKENS
  return min(asked, MAX_OUTPUT_TOKENS)


def _media(node: object) -> list[str]:
  """The inline base64 images and files in a request body."""
  found, stack = [], [node]
  while stack:
    value = stack.pop()
    if isinstance(value, list):
      stack.extend(value)
    elif isinstance(value, dict):
      stack.extend(value.values())
      found.extend(_inline_media(value))
  return found


def _inline_media(block: dict) -> list[str]:
  """What one content block carries inline: Anthropic's ``base64`` source, or
  Responses' ``data:`` image and file values."""
  inline = [block.get("data")] if block.get("type") == "base64" else []
  inline += [block.get("image_url"), block.get("file_data")]
  return [text for text in inline if isinstance(text, str) and len(text) > MEDIA_TOKENS]


def _input_tokens(body: dict, raw: bytes) -> int:
  media = _media(body)
  text_bytes = len(raw) - sum(len(item) for item in media)
  return text_bytes // BYTES_PER_TOKEN + len(media) * MEDIA_TOKENS


def confine_request(
  provider: str, path: str, raw: bytes, *, data_dir: str,
) -> tuple[bytes, int]:
  """The body to send on, and the tokens it counts against its ticket.
  ``raw`` is a JSON object already cut to what a confined agent may ask
  (``agent_gateway.filter_body``)."""
  body = json.loads(raw)
  if "model" in body:
    body["model"] = _allowed_model(provider, body["model"], data_dir)
  output = _output_tokens(provider, path, body)
  return json.dumps(body).encode(), _input_tokens(body, raw) + output
