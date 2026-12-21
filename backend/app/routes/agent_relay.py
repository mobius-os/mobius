"""The guest's own Möbius as the model relay for a host's guest-agent runs.

The host's Agent Gateway forwards each model request of a guest's run here
instead of adding the host owner's login. This Möbius checks the run's ticket,
adds the guest's own login, and calls the provider, streaming the reply back
(``agent_relay``). The login never leaves this server.

The host proves itself with the relay secret this Möbius gave it when the
guest accepted the invitation; the secret only asks for a ticket, given only
soon after the guest acted in that project (``agent_relay.create_ticket``),
and the ticket is what a model request presents.
A request carries only what the Agent Gateway lets a confined agent ask:
no hosted MCP servers, containers or provider-run tools other than web
search, and no content the provider would fetch (``agent_gateway.filter_body``).
It also runs on a model the guest can use, asks for no more than an output
ceiling, and counts its tokens against the ticket's budget
(``agent_relay_limits``).
"""

from __future__ import annotations

import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app import agent_gateway, agent_relay, agent_relay_limits, agent_relay_usage, models, settled
from app.config import get_settings
from app.database import SessionLocal, get_db

log = logging.getLogger("mobius.agent_relay")
router = APIRouter(prefix="/api/agent-relay", tags=["agent-relay"])

RELAY_HEADER = "x-mobius-relay"


class TicketRequest(BaseModel):
  model_config = ConfigDict(extra="ignore")
  run: str = Field(min_length=1, max_length=64)
  provider: str = Field(min_length=1, max_length=16)
  # The guest's chat on the host the run belongs to. A host from before it
  # was sent names none; its runs then need any recent action in the project.
  chat: str | None = Field(default=None, min_length=1, max_length=64)


def _error(status: int, message: str) -> JSONResponse:
  return JSONResponse(
    {"type": "error", "error": {"type": "relay_error", "message": message}},
    status_code=status,
  )


@router.post("/ticket")
def create_ticket(
  body: TicketRequest,
  request: Request,
  db: Session = Depends(get_db),
):
  """One run's ticket, for a host that presents its relay secret."""
  grant = agent_relay.grant_for_secret(db, request.headers.get(RELAY_HEADER, ""))
  if grant is None or not agent_relay.grant_current(db, grant):
    raise HTTPException(403, "This Möbius does not relay for that host.")
  if body.provider not in agent_gateway.WIRE:
    raise HTTPException(400, "That provider is not relayed.")
  try:
    row = agent_relay.create_ticket(
      db, grant, run=body.run, provider=body.provider, chat=body.chat,
    )
  except agent_relay.NotOwnersRun as exc:
    raise HTTPException(403, {
      "code": agent_relay.OWNER_INACTIVE,
      "message": "This Möbius's owner has not asked for work there lately.",
    }) from exc
  except agent_relay.TooManyTickets as exc:
    raise HTTPException(429, "Too many runs were started for that host recently.") from exc
  db.commit()
  return {"ticket": row.id, "expires_at": row.expires_at.isoformat()}


async def _relay(
  upstream: agent_gateway.Upstream, body: bytes, ticket_id: str, reserved: int,
  meter: agent_relay_usage.UsageMeter | None,
):
  client = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=20))
  try:
    reply = await client.send(
      client.build_request(
        "POST", upstream.url, headers=upstream.headers, content=body
      ),
      stream=True,
    )
  except httpx.HTTPError as exc:
    await client.aclose()
    return _error(502, f"The AI provider is unreachable ({type(exc).__name__}).")
  if meter is not None:
    meter.begin(reply.status_code, reply.headers.get("content-type"))

  async def stream():
    try:
      async for chunk in reply.aiter_bytes():
        if meter is not None:
          meter.feed(chunk)
        yield chunk
    finally:
      teardown = settled.Teardown(log, f"ticket={ticket_id}")
      await teardown.step(reply.aclose(), "Closing the provider reply")
      await teardown.step(client.aclose(), "Closing the provider client")
      if meter is not None:
        await teardown.step(
          settled.run_settled(_settle, ticket_id, reserved, meter),
          "Counting the provider's reported usage",
        )
      teardown.finish()

  headers = {
    k: v for k, v in reply.headers.items() if k.lower() in agent_gateway.REPLY_HEADERS
  }
  return StreamingResponse(
    stream(),
    status_code=reply.status_code,
    headers=headers,
    media_type=reply.headers.get("content-type"),
  )


def _settle(ticket_id: str, reserved: int, meter: agent_relay_usage.UsageMeter) -> None:
  """Charge a ticket what the provider says a request used beyond what was
  reserved for it. The reservation stays the charge when the reply reported no
  usage or less. A request is only ever charged more, never refunded, so the
  reservation is a floor and nothing it let through is counted at less: the
  provider's figure is for a request that has already run, so the worst a
  guest's host can do with input the body hides is overshoot once, by the one
  request in flight. Off the event loop, as it commits."""
  actual = meter.tokens()
  if actual is None or actual <= reserved:
    return
  with SessionLocal() as db:
    agent_relay.ticket_owes(db, ticket_id, actual - reserved)


def _admit(ticket_id: str) -> str | JSONResponse:
  """The provider a ticket's model request goes to, counting the request, or
  the refusal to send back, before the body is read or the guest's login is
  prepared: a request refused later still used one of the ticket's requests.
  The tokens are counted apart (``_charge``), once the body is read.

  Runs in a worker thread with its own session: it commits on every model
  request, and a commit on the event loop would stall every other request
  and stream while it waits for the database."""
  with SessionLocal() as db:
    row = agent_relay.ticket(db, ticket_id)
    grant = db.get(models.AgentRelayGrant, row.grant_id) if row is not None else None
    if grant is None:
      return _error(403, "This relay ticket is not valid.")
    if not agent_relay.grant_current(db, grant):
      # The guest removed the project here or its access ran out.
      return _error(403, "This Möbius no longer relays for that project.")
    if not agent_relay.ticket_allows(db, row):
      return _error(403, "This relay ticket has expired.")
    return row.provider


def _charge(ticket_id: str, tokens: int) -> JSONResponse | None:
  """Count one model request's tokens against its ticket, or the refusal to
  send back once it has expired or its token budget cannot cover them. Off the
  event loop, as it commits on every model request."""
  with SessionLocal() as db:
    row = agent_relay.ticket(db, ticket_id)
    if row is None or not agent_relay.ticket_spends(db, row, tokens):
      return _error(403, "This relay ticket has expired or used up its budget.")
  return None


@router.post("/{ticket_id}/{path:path}")
async def relay_model_request(ticket_id: str, path: str, request: Request):
  """One model request of a guest's run, with the guest's own login added."""
  provider = await settled.run_settled(_admit, ticket_id)
  if isinstance(provider, JSONResponse):
    return provider
  raw = await request.body()
  try:
    target = agent_gateway.endpoint_for(provider, path)
    # Provider web search stays, as a project's agents may search; anything
    # else the provider would run or fetch outside the request goes.
    body, _removed = agent_gateway.filter_body(raw, web=True)
    upstream = await agent_gateway.provider_upstream(
      provider, target, request.url.query, dict(request.headers),
      data_dir=get_settings().data_dir,
    )
    # The host chose this body, so the guest holds it to its own models and an
    # output ceiling, and counts it against the ticket's token budget. It
    # follows the upstream, as only that says whether it takes an output limit.
    body, tokens = agent_relay_limits.confine_request(
      provider, target, body, data_dir=get_settings().data_dir,
      output_limit=upstream.takes_output_limit,
    )
  except agent_gateway.GatewayError as exc:
    return _error(exc.status, exc.message)
  refused = await settled.run_settled(_charge, ticket_id, tokens)
  if refused is not None:
    return refused
  meter = None
  if target in agent_relay_limits.GENERATING:
    meter = agent_relay_usage.UsageMeter(agent_gateway.WIRE[provider])
  return await _relay(upstream, body, ticket_id, tokens, meter)
