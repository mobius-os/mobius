"""The guest's own Möbius as the model relay for a host's guest-agent runs.

A guest's agent runs on the host, but the guest's own subscription pays: the
host's Agent Gateway forwards each model request to the guest's Möbius, which
checks a per-run ticket and adds the guest's own login (``agent_relay``)."""

import uuid

import httpx
import pytest

from app import agent_gateway, agent_relay, agent_relay_limits, models, project_guest_chats, providers
from app.agent_roles import AgentKey


def _project(client, auth, name="Shared project"):
  response = client.post(
    "/api/projects", headers=auth, json={"name": name, "template_id": "blank"},
  )
  assert response.status_code == 200, response.text
  return response.json()


def _member(db, project_id, handle="sam"):
  member = models.ProjectMember(
    id=str(uuid.uuid4()), project_id=project_id, display_name="Sam",
    role="editor", token_epoch=0, handle=handle,
  )
  db.add(member)
  db.commit()
  return member


def _guest_chat(db, project_id, member):
  project = db.get(models.Project, project_id)
  chat = project_guest_chats.create(db, project, member)
  db.commit()
  return chat


# --- the guest's Möbius: grants and tickets ---------------------------------

def _grant(db, secret="s" * 40):
  """A host's grant under an accepted invitation to its project, in which the
  owner has just used ``chat-1``."""
  invite = _accepted_invite(db)
  grant = agent_relay.set_grant_secret(db, invite, secret)
  db.commit()
  agent_relay.record_owner_action(invite.id, "chat-1")
  return grant, secret


def _invite_of(db, grant):
  return db.get(models.ReceivedProjectInvite, grant.invite_id)


def _accepted_invite(db, remote_project_id="proj-1", host="peer.example", expires_in=None, accepted_ago=None):
  from datetime import timedelta

  from app.routes.project_handle_invites import _seal
  from app.timeutil import now_naive_utc

  now = now_naive_utc()
  row = models.ReceivedProjectInvite(
    id=str(uuid.uuid4()), delivery_key=str(uuid.uuid4()), role="editor",
    from_handle="host", from_host=host,
    project_name="Shared", status="accepted", remote_project=True,
    remote_project_id=remote_project_id, access_token_sealed=_seal("tok-" + host),
    access_expires_at=now + (expires_in or timedelta(days=30)),
    received_at=now, expires_at=now + timedelta(days=1),
    responded_at=now - (accepted_ago or timedelta(0)),
  )
  db.add(row)
  db.commit()
  return row


def _relay_reaches_the_provider(monkeypatch):
  """Stand in for the provider, so a relay request that passes every check
  answers 200."""
  from fastapi.responses import JSONResponse

  from app.routes import agent_relay as relay_routes

  async def provider_upstream(provider, target, query, headers, *, data_dir):
    return agent_gateway.Upstream("https://provider.example/" + target, {})

  async def relay(upstream, body, *_billing):
    return JSONResponse({"relayed": upstream.url})

  monkeypatch.setattr(agent_gateway, "provider_upstream", provider_upstream)
  monkeypatch.setattr(relay_routes, "_relay", relay)


def _ask_ticket(client, secret, chat="chat-1"):
  body = {"run": "run-1", "provider": "claude"}
  if chat is not None:
    body["chat"] = chat
  return client.post(
    "/api/agent-relay/ticket", json=body, headers={"X-Mobius-Relay": secret},
  )


def test_grant_secret_round_trip(db):
  grant, secret = _grant(db)
  assert agent_relay.grant_for_secret(db, secret).id == grant.id
  assert agent_relay.grant_for_secret(db, "not-the-secret") is None


def test_a_new_secret_keeps_runs_in_progress_going(db):
  grant, first = _grant(db, "a" * 40)
  row = agent_relay.create_ticket(db, grant, run="run-1", provider="claude", chat="chat-1")
  db.commit()
  again = agent_relay.set_grant_secret(db, _invite_of(db, grant), "b" * 40)
  db.commit()
  assert again.id == grant.id
  assert agent_relay.grant_for_secret(db, "a" * 40) is None
  assert agent_relay.grant_for_secret(db, "b" * 40).id == grant.id
  # The run that started under the old secret keeps its ticket.
  assert agent_relay.ticket_allows(db, agent_relay.ticket(db, row.id)) is True


def test_ticket_is_bound_and_capped(db):
  grant, _secret = _grant(db)
  row = agent_relay.create_ticket(db, grant, run="run-1", provider="claude", chat="chat-1")
  db.commit()
  assert agent_relay.ticket(db, row.id).run == "run-1"
  assert agent_relay.ticket(db, row.id).provider == "claude"
  assert agent_relay.ticket_allows(db, row) is True
  assert row.requests == 1


def test_expired_ticket_is_refused(db):
  from app.timeutil import now_naive_utc
  from datetime import timedelta

  grant, _secret = _grant(db)
  row = agent_relay.create_ticket(db, grant, run="run-1", provider="claude", chat="chat-1")
  row.expires_at = now_naive_utc() - timedelta(minutes=1)
  db.commit()
  assert agent_relay.ticket_allows(db, row) is False


# --- the guest's Möbius: the ticket route -----------------------------------

def test_ticket_route_needs_the_secret(client, db):
  _row, secret = _grant(db)
  ok = _ask_ticket(client, secret)
  assert ok.status_code == 200, ok.text
  assert ok.json()["ticket"]
  assert _ask_ticket(client, "wrong").status_code == 403


def test_a_host_gets_tickets_only_for_a_chat_the_owner_used_lately(client, db):
  from datetime import timedelta

  grant, secret = _grant(db)
  assert _ask_ticket(client, secret).status_code == 200
  # A chat the owner never acted in, or not lately, runs nothing on their
  # subscription, however the host names the run.
  assert _ask_ticket(client, secret, chat="another-chat").status_code == 403
  acted = db.query(models.AgentRelayChat).one()
  acted.acted_at -= agent_relay.ACTION_WINDOW + timedelta(minutes=1)
  db.commit()
  assert _ask_ticket(client, secret).status_code == 403
  # A host from before chats were named gets a ticket only while the owner
  # acted somewhere in the project lately: the same window, not a way round it.
  assert _ask_ticket(client, secret, chat=None).status_code == 403
  # Acting there again opens it again.
  agent_relay.record_owner_action(grant.invite_id, "chat-1")
  assert _ask_ticket(client, secret).status_code == 200
  assert _ask_ticket(client, secret, chat=None).status_code == 200


def test_chats_not_acted_in_lately_are_forgotten(db):
  from datetime import timedelta

  from app.timeutil import now_naive_utc

  grant, _secret = _grant(db)
  db.query(models.AgentRelayChat).update(
    {models.AgentRelayChat.acted_at: now_naive_utc() - agent_relay.ACTION_WINDOW - timedelta(minutes=1)},
  )
  db.commit()
  agent_relay.record_owner_action(grant.invite_id, "chat-2")
  db.expire_all()
  assert [row.chat_id for row in db.query(models.AgentRelayChat).filter_by(grant_id=grant.id)] == ["chat-2"]


def test_a_relayed_request_carries_only_what_the_gateway_allows(client, db, monkeypatch):
  import json

  from fastapi.responses import JSONResponse

  from app.routes import agent_relay as relay_routes

  _relay_reaches_the_provider(monkeypatch)
  sent = []

  async def relay(upstream, body, *_billing):
    sent.append(json.loads(body))
    return JSONResponse({"relayed": upstream.url})

  monkeypatch.setattr(relay_routes, "_relay", relay)
  _grant_row, secret = _grant(db)
  ticket = _ask_ticket(client, secret).json()["ticket"]

  response = client.post(f"/api/agent-relay/{ticket}/v1/messages", json={
    "model": "m", "messages": [],
    "mcp_servers": [{"type": "url", "url": "https://mcp.example"}],
    "container": "c-1",
    "tools": [
      {"name": "Bash", "input_schema": {"type": "object"}},
      {"type": "web_search_20250305", "name": "web_search"},
      {"type": "code_execution_20250522", "name": "code_execution"},
    ],
  })
  assert response.status_code == 200, response.text
  assert "mcp_servers" not in sent[0] and "container" not in sent[0]
  assert [tool["name"] for tool in sent[0]["tools"]] == ["Bash", "web_search"]

  fetched = client.post(f"/api/agent-relay/{ticket}/v1/messages", json={
    "messages": [{"role": "user", "content": [
      {"type": "document", "source": {"type": "url", "url": "https://elsewhere.example/a.pdf"}},
    ]}],
  })
  assert fetched.status_code == 403
  assert len(sent) == 1


def _sent_bodies(monkeypatch):
  """The bodies the relay would send on to the provider."""
  import json

  from fastapi.responses import JSONResponse

  from app.routes import agent_relay as relay_routes

  _relay_reaches_the_provider(monkeypatch)
  sent = []

  async def relay(upstream, body, *_billing):
    sent.append(json.loads(body))
    return JSONResponse({"relayed": upstream.url})

  monkeypatch.setattr(relay_routes, "_relay", relay)
  return sent


def test_a_relayed_request_is_held_to_the_guests_models_and_an_output_ceiling(client, db, monkeypatch):
  sent = _sent_bodies(monkeypatch)
  _grant_row, secret = _grant(db)
  ticket = _ask_ticket(client, secret).json()["ticket"]

  honest = client.post(f"/api/agent-relay/{ticket}/v1/messages", json={
    "model": "claude-sonnet-4-6", "max_tokens": 32000, "messages": [],
  })
  greedy = client.post(f"/api/agent-relay/{ticket}/v1/messages", json={
    "model": "a-model-the-guest-never-offered", "max_tokens": 5_000_000, "messages": [],
  })

  assert honest.status_code == 200 and greedy.status_code == 200
  assert (sent[0]["model"], sent[0]["max_tokens"]) == ("claude-sonnet-4-6", 32000)
  assert sent[1]["model"] in providers.known_model_ids("claude")
  assert sent[1]["max_tokens"] <= agent_relay_limits.MAX_OUTPUT_TOKENS


def test_a_spent_ticket_is_refused_before_the_guests_login_is_touched(client, db, monkeypatch):
  from datetime import timedelta

  from app.timeutil import now_naive_utc

  async def provider_upstream(*_args, **_kwargs):
    raise AssertionError("the guest's login was prepared for a refused ticket")

  monkeypatch.setattr(agent_gateway, "provider_upstream", provider_upstream)
  _grant_row, secret = _grant(db)
  ticket = _ask_ticket(client, secret).json()["ticket"]
  row = db.get(models.AgentRelayTicket, ticket)
  row.expires_at = now_naive_utc() - timedelta(seconds=1)
  db.commit()

  expired = client.post(f"/api/agent-relay/{ticket}/v1/messages", json={"model": "claude-sonnet-4-6", "max_tokens": 1})

  assert expired.status_code == 403
  assert expired.json()["error"]["message"] == "This relay ticket has expired."
  row.expires_at = now_naive_utc() + timedelta(hours=1)
  row.tokens_used = agent_relay.TICKET_MAX_TOKENS
  db.commit()
  assert client.post(f"/api/agent-relay/{ticket}/v1/messages", json={}).status_code == 403


def test_a_refused_request_still_uses_one_of_the_tickets_requests(client, db, monkeypatch):
  sent = _sent_bodies(monkeypatch)
  _grant_row, secret = _grant(db)
  ticket = _ask_ticket(client, secret).json()["ticket"]

  def used():
    db.expire_all()
    row = db.get(models.AgentRelayTicket, ticket)
    return row.requests, row.tokens_used

  url = f"/api/agent-relay/{ticket}/v1/messages"
  # A body that is not JSON, one the guest refuses, and an endpoint that is not
  # relayed are each counted as on the base, and cost no tokens.
  assert client.post(url, content=b"not json").status_code == 400
  assert client.post(url, json={"model": "claude-sonnet-4-6", "max_tokens": "many"}).status_code == 400
  assert client.post(f"/api/agent-relay/{ticket}/v1/nothing", json={}).status_code == 404
  assert used() == (3, 0)

  # So is a request whose provider login cannot be prepared.
  async def no_login(*_args, **_kwargs):
    raise agent_gateway.GatewayError(503, "Claude is not connected or its login has expired.")

  monkeypatch.setattr(agent_gateway, "provider_upstream", no_login)
  assert client.post(url, json={"model": "claude-sonnet-4-6", "max_tokens": 5}).status_code == 503
  assert used() == (4, 0)
  assert sent == []


def test_a_ticket_stops_relaying_once_its_token_budget_is_used(client, db, monkeypatch):
  sent = _sent_bodies(monkeypatch)
  monkeypatch.setattr(agent_relay, "TICKET_MAX_TOKENS", 3 * 1000 + 100)
  _grant_row, secret = _grant(db)
  ticket = _ask_ticket(client, secret).json()["ticket"]
  request = {"model": "claude-sonnet-4-6", "max_tokens": 1000, "messages": []}

  answers = [
    client.post(f"/api/agent-relay/{ticket}/v1/messages", json=request).status_code
    for _ in range(5)
  ]

  assert answers == [200, 200, 200, 403, 403]
  assert len(sent) == 3


def _sse(*events):
  """Server-sent events as a provider sends them, one named event each."""
  import json

  return b"".join(
    b"event: " + name.encode() + b"\ndata: " + json.dumps(data).encode() + b"\n\n"
    for name, data in events
  )


def _anthropic_stream(input_tokens, output_tokens, cache_write=0, cache_read=0):
  return _sse(
    ("message_start", {"type": "message_start", "message": {"usage": {
      "input_tokens": input_tokens, "cache_creation_input_tokens": cache_write,
      "cache_read_input_tokens": cache_read, "output_tokens": 1,
    }}}),
    ("content_block_delta", {"type": "content_block_delta", "delta": {"text": "a usage report"}}),
    ("message_delta", {"type": "message_delta", "usage": {"output_tokens": output_tokens}}),
    ("message_stop", {"type": "message_stop"}),
  )


def _responses_stream(input_tokens, output_tokens):
  return _sse(
    ("response.created", {"type": "response.created", "response": {"usage": None}}),
    ("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hi"}),
    ("response.completed", {"type": "response.completed", "response": {"usage": {
      "input_tokens": input_tokens, "output_tokens": output_tokens, "total_tokens": 0,
      "input_tokens_details": {"cached_tokens": 40},
    }}}),
  )


def _anthropic_json(input_tokens, output_tokens, cache_write=0, cache_read=0):
  import json

  return json.dumps({"type": "message", "content": [], "usage": {
    "input_tokens": input_tokens, "cache_creation_input_tokens": cache_write,
    "cache_read_input_tokens": cache_read, "output_tokens": output_tokens,
  }}).encode()


def _responses_json(input_tokens, output_tokens):
  import json

  return json.dumps({"object": "response", "usage": {
    "input_tokens": input_tokens, "output_tokens": output_tokens,
  }}).encode()


def _meter_reading(wire, status, content_type, reply, piece=0):
  """What a meter reports once ``reply`` has passed through it, whole or in
  pieces of ``piece`` bytes."""
  from app.agent_relay_usage import UsageMeter

  meter = UsageMeter(wire)
  meter.begin(status, content_type)
  for start in range(0, len(reply), piece or len(reply) or 1):
    meter.feed(reply[start:start + (piece or len(reply))])
  return meter.tokens()


SSE, JSON_TYPE = "text/event-stream; charset=utf-8", "application/json"


@pytest.mark.parametrize("piece", [0, 1, 7])
@pytest.mark.parametrize("wire, content_type, reply, expected", [
  # Anthropic counts cache writes and reads as input, apart from input_tokens.
  ("anthropic", SSE, _anthropic_stream(1000, 250, cache_write=30, cache_read=400), 1680),
  ("anthropic", JSON_TYPE, _anthropic_json(1000, 250, cache_write=30, cache_read=400), 1680),
  # OpenAI's input_tokens already includes its cached tokens.
  ("responses", SSE, _responses_stream(900, 100), 1000),
  ("responses", JSON_TYPE, _responses_json(900, 100), 1000),
])
def test_the_usage_a_provider_reports_is_read_from_its_stream_or_reply(wire, content_type, reply, expected, piece):
  assert _meter_reading(wire, 200, content_type, reply, piece) == expected


def test_usage_in_the_final_event_counts_input_the_first_event_did_not_have():
  # With provider-run search, Anthropic's closing event repeats the input
  # counted so far, search results included; the larger figure is the bill.
  reply = _sse(
    ("message_start", {"type": "message_start", "message": {"usage": {"input_tokens": 100, "output_tokens": 1}}}),
    ("message_delta", {"type": "message_delta", "usage": {"input_tokens": 40_000, "output_tokens": 300}}),
  )
  assert _meter_reading("anthropic", 200, SSE, reply) == 40_300


def test_a_reply_without_usage_or_after_a_failure_reports_none():
  none = _sse(("message_stop", {"type": "message_stop"}))
  assert _meter_reading("anthropic", 200, SSE, none) is None
  assert _meter_reading("anthropic", 200, JSON_TYPE, b"{not json") is None
  assert _meter_reading("responses", 200, JSON_TYPE, b"") is None
  assert _meter_reading("anthropic", 529, JSON_TYPE, _anthropic_json(10, 10)) is None
  assert _meter_reading("anthropic", 429, SSE, _anthropic_stream(10, 10)) is None


def test_a_stream_that_ends_early_reports_the_usage_it_had_sent():
  started = _anthropic_stream(5000, 90).split(b"event: content_block_delta")[0]
  assert _meter_reading("anthropic", 200, SSE, started) == 5001


def test_a_line_too_long_to_read_is_skipped_and_the_next_one_still_counts(monkeypatch):
  from app import agent_relay_usage

  monkeypatch.setattr(agent_relay_usage, "MAX_READ_BYTES", 300)
  long = b"data: " + b'{"usage":' + b"x" * 500 + b"}\n"
  reply = long + _anthropic_stream(100, 10)
  assert _meter_reading("anthropic", 200, SSE, reply, piece=13) == 110


REAL_ASYNC_CLIENT = httpx.AsyncClient


def _provider_replies(monkeypatch, status, content_type, reply, piece=7):
  """Stand in for the provider's server: ``reply`` goes back in pieces of
  ``piece`` bytes. The relay itself runs, so what a client receives is what
  its own stream hands on."""
  async def provider_upstream(provider, target, query, headers, *, data_dir):
    return agent_gateway.Upstream("https://provider.example/" + target, {})

  async def pieces():
    for start in range(0, len(reply), piece):
      yield reply[start:start + piece]

  transport = httpx.MockTransport(lambda _request: httpx.Response(
    status, headers={"content-type": content_type}, content=pieces(),
  ))
  monkeypatch.setattr(agent_gateway, "provider_upstream", provider_upstream)
  monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: REAL_ASYNC_CLIENT(transport=transport, **kw))


ASKS = {
  "claude": ("v1/messages", {"model": "claude-sonnet-4-6", "max_tokens": 1000, "messages": []}),
  "codex": ("v1/responses", {"model": "gpt-5.5", "max_output_tokens": 1000, "input": []}),
}


def _tokens_used(db, ticket):
  db.expire_all()
  return db.get(models.AgentRelayTicket, ticket).tokens_used


def _ticket_for(client, db, provider):
  _grant_row, secret = _grant(db)
  response = client.post(
    "/api/agent-relay/ticket", headers={"X-Mobius-Relay": secret},
    json={"run": "run-1", "provider": provider, "chat": "chat-1"},
  )
  return response.json()["ticket"]


@pytest.mark.parametrize("provider, content_type, reply", [
  ("claude", SSE, _anthropic_stream(200_000, 400, cache_read=50_000)),
  ("claude", JSON_TYPE, _anthropic_json(200_000, 400, cache_read=50_000)),
  ("codex", SSE, _responses_stream(250_000, 400)),
  ("codex", JSON_TYPE, _responses_json(250_000, 400)),
])
def test_a_reply_that_used_more_than_was_reserved_is_charged_what_it_used(client, db, monkeypatch, provider, content_type, reply):
  # Search results, PDF pages and stored context are input the body does not
  # show: the provider's own figure is charged, the bytes sent on are not
  # changed, and the ticket then admits nothing more.
  monkeypatch.setattr(agent_relay, "TICKET_MAX_TOKENS", 250_000)
  path, ask = ASKS[provider]
  ticket = _ticket_for(client, db, provider)
  _provider_replies(monkeypatch, 200, content_type, reply)

  first = client.post(f"/api/agent-relay/{ticket}/{path}", json=ask)

  assert first.status_code == 200
  assert first.content == reply
  assert _tokens_used(db, ticket) == 250_400
  second = client.post(f"/api/agent-relay/{ticket}/{path}", json=ask)
  assert second.status_code == 403


def test_a_ticket_whose_replies_used_its_budget_admits_no_further_request(client, db, monkeypatch):
  # The reservation (about 1,000) fit the budget; the reply's figure used it.
  monkeypatch.setattr(agent_relay, "TICKET_MAX_TOKENS", 4000)
  path, ask = ASKS["claude"]
  ticket = _ticket_for(client, db, "claude")
  _provider_replies(monkeypatch, 200, SSE, _anthropic_stream(3900, 100))

  answers = [client.post(f"/api/agent-relay/{ticket}/{path}", json=ask) for _ in range(2)]

  assert [a.status_code for a in answers] == [200, 403]
  assert _tokens_used(db, ticket) == 4000


@pytest.mark.parametrize("content_type, reply", [
  (SSE, _anthropic_stream(10, 5)),
  (SSE, _sse(("message_stop", {"type": "message_stop"}))),
  (JSON_TYPE, b"not a usage report"),
  (JSON_TYPE, _anthropic_json(10, 5)),
])
def test_a_reply_that_used_less_or_said_nothing_keeps_the_reservation(client, db, monkeypatch, content_type, reply):
  path, ask = ASKS["claude"]
  ticket = _ticket_for(client, db, "claude")
  # What a request is reserved: the first reply reports a figure over it.
  _provider_replies(monkeypatch, 200, JSON_TYPE, b"{}")
  client.post(f"/api/agent-relay/{ticket}/{path}", json=ask)
  reserved = _tokens_used(db, ticket)
  assert reserved >= 1000

  _provider_replies(monkeypatch, 200, content_type, reply)
  answer = client.post(f"/api/agent-relay/{ticket}/{path}", json=ask)

  assert answer.status_code == 200 and answer.content == reply
  assert _tokens_used(db, ticket) == 2 * reserved


def test_a_failed_provider_reply_keeps_the_reservation(client, db, monkeypatch):
  path, ask = ASKS["claude"]
  ticket = _ticket_for(client, db, "claude")
  _provider_replies(monkeypatch, 529, JSON_TYPE, b"{}")
  client.post(f"/api/agent-relay/{ticket}/{path}", json=ask)
  reserved = _tokens_used(db, ticket)

  _provider_replies(monkeypatch, 529, JSON_TYPE, _anthropic_json(900_000, 1))
  assert client.post(f"/api/agent-relay/{ticket}/{path}", json=ask).status_code == 529
  assert _tokens_used(db, ticket) == 2 * reserved


def test_counting_the_reported_usage_happens_off_the_event_loop(client, db, monkeypatch):
  path, ask = ASKS["claude"]
  ticket = _ticket_for(client, db, "claude")
  _provider_replies(monkeypatch, 200, SSE, _anthropic_stream(500_000, 10))

  response, on_loop = _commits_on_the_event_loop(
    lambda: client.post(f"/api/agent-relay/{ticket}/{path}", json=ask),
  )

  assert response.status_code == 200
  assert on_loop == []
  assert _tokens_used(db, ticket) == 500_010


def _confine(provider, path, body, **kwargs):
  import json

  out, tokens = agent_relay_limits.confine_request(
    provider, path, json.dumps(body).encode(), data_dir="/nonexistent", **kwargs,
  )
  return json.loads(out), tokens


def test_a_request_is_confined_by_the_wire_it_speaks():
  ceiling = agent_relay_limits.MAX_OUTPUT_TOKENS
  body, _ = _confine("codex", "v1/responses", {"model": "gpt-5.5", "max_output_tokens": 10**7})
  assert body["max_output_tokens"] == ceiling
  # An honest limit under the ceiling goes on unchanged.
  body, _ = _confine("codex", "v1/responses", {"model": "gpt-5.5", "max_output_tokens": 4096})
  assert body["max_output_tokens"] == 4096
  # Counting tokens generates nothing.
  body, tokens = _confine("claude", "v1/messages/count_tokens", {"model": "claude-sonnet-4-6", "messages": []})
  assert tokens < 100 and "max_tokens" not in body
  with pytest.raises(agent_gateway.GatewayError) as refused:
    _confine("claude", "v1/messages", {"max_tokens": True})
  assert refused.value.status == 400


@pytest.mark.parametrize("provider, path, field", [
  ("codex", "v1/responses", "max_output_tokens"),
  ("claude", "v1/messages", "max_tokens"),
])
@pytest.mark.parametrize("asked", ["omitted", "null", "too large"])
def test_a_missing_or_excessive_output_limit_is_sent_on_as_the_ceiling(provider, path, field, asked):
  request = {"model": "gpt-5.5" if provider == "codex" else "claude-sonnet-4-6", "input": []}
  if asked != "omitted":
    request[field] = None if asked == "null" else 10**7

  body, tokens = _confine(provider, path, request)

  assert body[field] == agent_relay_limits.MAX_OUTPUT_TOKENS
  assert tokens >= agent_relay_limits.MAX_OUTPUT_TOKENS


def test_where_the_provider_takes_no_output_limit_the_models_own_maximum_is_reserved():
  body, tokens = _confine("codex", "v1/responses", {"model": "gpt-5.5", "input": []}, output_limit=False)
  assert "max_output_tokens" not in body
  assert tokens >= agent_relay_limits.UNCAPPED_OUTPUT_TOKENS


@pytest.mark.parametrize("stored", [
  {"previous_response_id": "resp_1"},
  {"conversation": "conv_1"},
  {"prompt": {"id": "pmpt_1"}},
  {"input": [{"type": "item_reference", "id": "msg_1"}]},
  {"input": [{"id": "msg_1"}]},
])
def test_context_stored_at_the_provider_is_not_relayed(stored):
  # Its size is not in the body, and a host that hangs up on the reply would
  # never be charged for it.
  with pytest.raises(agent_gateway.GatewayError) as refused:
    _confine("codex", "v1/responses", {"model": "gpt-5.5", **stored})
  assert refused.value.status == 403


def test_an_agents_own_replayed_items_are_relayed():
  items = [
    {"type": "message", "id": "msg_1", "role": "assistant", "content": []},
    {"role": "user", "content": "go on"},
    {"type": "function_call_output", "call_id": "call_1", "output": "done"},
  ]
  body, _ = _confine("codex", "v1/responses", {"model": "gpt-5.5", "input": items, "previous_response_id": None})
  assert body["input"] == items


def test_the_chatgpt_login_upstream_is_the_one_that_takes_no_output_limit(tmp_path):
  import asyncio
  import base64
  import json
  import time

  auth = tmp_path / "cli-auth" / "codex"
  auth.mkdir(parents=True)
  claims = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 3600}).encode()).decode()
  (auth / "auth.json").write_text(json.dumps({"tokens": {"access_token": f"x.{claims}.y"}}))
  upstream = asyncio.run(agent_gateway.provider_upstream("codex", "v1/responses", "", {}, data_dir=str(tmp_path)))
  assert upstream.takes_output_limit is False
  (auth / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-test"}))
  upstream = asyncio.run(agent_gateway.provider_upstream("codex", "v1/responses", "", {}, data_dir=str(tmp_path)))
  assert upstream.takes_output_limit is True


def test_the_provider_bound_request_carries_the_ceiling_when_the_caller_names_none(client, db, monkeypatch):
  sent = _sent_bodies(monkeypatch)
  _grant_row, secret = _grant(db)
  ticket = _ask_ticket(client, secret).json()["ticket"]

  for limit in ({}, {"max_tokens": None}, {"max_tokens": 10**7}, {"max_tokens": 1234}):
    request = {"model": "claude-sonnet-4-6", "messages": [], **limit}
    assert client.post(f"/api/agent-relay/{ticket}/v1/messages", json=request).status_code == 200

  assert [body["max_tokens"] for body in sent] == [agent_relay_limits.MAX_OUTPUT_TOKENS] * 3 + [1234]


def test_provider_web_search_reserves_a_call_for_each_search_it_may_make():
  search = {"type": "web_search_20250305", "name": "web_search"}

  def ask(tool=None, limit=1000):
    request = {"model": "claude-sonnet-4-6", "max_tokens": limit, "messages": []}
    return _confine("claude", "v1/messages", {**request, **({"tools": [tool]} if tool else {})})

  plain = ask()[1]
  body, tokens = ask({**search, "max_uses": 3})
  assert body["tools"][0]["max_uses"] == 3 and plain + 3 * 1000 <= tokens < plain + 3 * 1000 + 200
  # No bound is given one, so the reservation covers what can really run.
  body, tokens = ask(search)
  assert body["tools"][0]["max_uses"] == agent_relay_limits.DEFAULT_SEARCHES
  assert plain + agent_relay_limits.DEFAULT_SEARCHES * 1000 <= tokens < plain + agent_relay_limits.DEFAULT_SEARCHES * 1000 + 200
  body, _ = ask({**search, "max_uses": 10**6})
  assert body["tools"][0]["max_uses"] == agent_relay_limits.MAX_SEARCHES
  body, _ = ask({**search, "max_uses": None})
  assert body["tools"][0]["max_uses"] == agent_relay_limits.DEFAULT_SEARCHES
  # An agent's own tools are not searches, and counting tokens makes none.
  custom = {"name": "lookup", "input_schema": {"type": "object"}}
  body, tokens = ask(custom)
  assert body["tools"] == [custom] and tokens < plain + 100
  _, counted = _confine("claude", "v1/messages/count_tokens", {"model": "claude-sonnet-4-6", "tools": [search]})
  assert counted < 200


def _pdf(pages: int, filler: int = 0) -> str:
  import base64

  body = b"%%PDF-1.4\n1 0 obj << /Type /Pages /Count %d >> endobj\n" % pages
  body += b"".join(b"%d 0 obj << /Type /Page >> endobj\n" % (n + 2) for n in range(pages))
  return base64.b64encode(body + b"\0" * filler).decode()


def _message_with(block):
  return {"model": "claude-sonnet-4-6", "max_tokens": 10, "messages": [{"role": "user", "content": [block]}]}


def test_media_is_reserved_for_what_it_costs_the_provider(monkeypatch):
  per_image, per_page = agent_relay_limits.MEDIA_TOKENS, agent_relay_limits.PDF_PAGE_TOKENS
  empty = _confine("claude", "v1/messages", _message_with({"type": "text", "text": ""}))[1]

  def cost(block):
    return _confine("claude", "v1/messages", _message_with(block))[1] - empty

  # A screenshot sent again with every request costs its tokens, not its bytes.
  screenshot = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "A" * 4_000_000}}
  assert per_image <= cost(screenshot) < per_image + 500
  # A document costs a page's text and image for each of its pages (the
  # ``/Pages`` tree node is not one), and 12 pages are not a flat 2,000.
  pdf = lambda data: {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data}}
  assert 12 * per_page <= cost(pdf(_pdf(12))) < 12 * per_page + 500
  # Pages hidden in compressed streams are still bounded by the file's size.
  assert cost(pdf(_pdf(1, filler=2_000_000))) >= 100 * per_page
  # Other files are counted by size as text, not as one flat item.
  text = {"type": "document", "source": {"type": "base64", "media_type": "text/plain", "data": "QUJD" * 100_000}}
  assert cost(text) >= 300_000 // agent_relay_limits.BYTES_PER_TOKEN
  # Responses carries the same files as data: values.
  data_uri = "data:application/pdf;base64," + _pdf(7)
  _, tokens = _confine("codex", "v1/responses", {
    "model": "gpt-5.5", "max_output_tokens": 10, "input": [{"content": [{"type": "input_file", "file_data": data_uri}]}],
  })
  assert 7 * per_page <= tokens < 7 * per_page + 600
  # No document is reserved past the pages the provider takes.
  monkeypatch.setattr(agent_relay_limits, "MAX_PDF_PAGES", 3)
  assert cost(pdf(_pdf(12))) < 3 * per_page + 500


def test_a_model_the_guest_cannot_use_falls_back_to_their_default_or_is_refused(monkeypatch):
  import json

  def ask(model):
    raw = json.dumps({"model": model, "max_tokens": 10}).encode()
    return json.loads(agent_relay_limits.confine_request("claude", "v1/messages", raw, data_dir="/x")[0])["model"]

  monkeypatch.setattr(providers, "effective_agent_settings", lambda *_a, **_k: {"model": "claude-haiku-4-5-20251001"})
  assert ask("claude-opus-4-8") == "claude-opus-4-8"
  assert ask("gpt-5.5") == "claude-haiku-4-5-20251001"
  assert ask(["not", "a", "name"]) == "claude-haiku-4-5-20251001"
  monkeypatch.setattr(providers, "effective_agent_settings", lambda *_a, **_k: {"model": None})
  monkeypatch.setattr(providers, "DEFAULT_BACKGROUND_MODELS", {})
  with pytest.raises(agent_gateway.GatewayError) as refused:
    ask("gpt-5.5")
  assert refused.value.status == 403


def test_concurrent_requests_cannot_both_spend_the_last_of_a_ticket_budget(db, monkeypatch):
  grant, _secret = _grant(db)
  row = agent_relay.create_ticket(db, grant, run="run-1", provider="claude", chat="chat-1")
  db.commit()
  monkeypatch.setattr(agent_relay, "TICKET_MAX_TOKENS", 100)
  # Two requests that each passed an earlier look at the same row.
  other = db.get(models.AgentRelayTicket, row.id)
  assert agent_relay.ticket_spends(db, row, 60) is True
  assert agent_relay.ticket_spends(db, other, 60) is False
  db.expire_all()
  assert db.get(models.AgentRelayTicket, row.id).tokens_used == 60


def test_tickets_from_before_the_token_budget_gain_the_count_on_upgrade(tmp_path):
  from sqlalchemy import create_engine, text

  from app import schema_migrations

  eng = create_engine(f"sqlite:///{tmp_path / 'tickets.db'}")
  schema_migrations._add_agent_relay_ticket_tokens(eng)  # no ticket table yet: nothing to do
  with eng.begin() as conn:
    conn.execute(text("CREATE TABLE agent_relay_tickets (id VARCHAR(8) PRIMARY KEY, requests INTEGER)"))
    conn.execute(text("INSERT INTO agent_relay_tickets (id, requests) VALUES ('t', 7)"))
  schema_migrations._add_agent_relay_ticket_tokens(eng)
  schema_migrations._add_agent_relay_ticket_tokens(eng)  # a retry after a crash
  with eng.connect() as conn:
    assert conn.execute(text("SELECT requests, tokens_used FROM agent_relay_tickets")).one() == (7, 0)


def test_access_a_host_says_never_ends_does_not_keep_its_relay(client, db):
  grant, secret = _grant(db)
  invite = _invite_of(db, grant)
  invite.access_expires_at = None
  db.commit()
  assert _ask_ticket(client, secret).status_code == 403


def test_access_stored_before_the_bound_is_bounded_once_on_upgrade(db):
  """Access a host stretched before stored access was bounded is bounded
  once, from the upgrade, as if just stored: not by a cutoff that moves with
  the clock, under which a refused expiry turns valid by itself."""
  from datetime import datetime, timedelta

  from app import schema_migrations
  from app.database import engine
  from app.timeutil import now_naive_utc

  stretched = {
    "never": None, "year 9999": datetime(9999, 12, 31), "32 days": now_naive_utc() + timedelta(days=32),
  }
  rows = {name: _accepted_invite(db, remote_project_id=name) for name in [*stretched, "honest"]}
  for name, expires_at in stretched.items():
    rows[name].access_expires_at = expires_at
  honest = rows["honest"].access_expires_at
  db.commit()

  def bound():
    schema_migrations._bound_remote_project_access(engine)
    db.expire_all()
    return {name: db.get(models.ReceivedProjectInvite, row.id).access_expires_at for name, row in rows.items()}

  bounded = bound()
  assert bounded.pop("honest") == honest
  assert all(now_naive_utc() < at <= now_naive_utc() + timedelta(days=31) for at in bounded.values())
  # Running again (a retry after a crash) moves nothing.
  assert bound() == {**bounded, "honest": honest}


def test_routine_renewal_keeps_the_relay_and_the_owners_recent_chats(client, db):
  from app import remote_project_access

  grant, secret = _grant(db)
  invite = _invite_of(db, grant)
  remote_project_access.store_token(invite.id, "renewed-token-" + "x" * 20)
  db.expire_all()
  assert agent_relay.grant_for_secret(db, secret).id == grant.id
  assert _ask_ticket(client, secret).status_code == 200


@pytest.mark.parametrize("exp", [253402300799, 10**30])
def test_a_renewed_token_cannot_stretch_access_past_a_month(db, exp):
  import base64
  import json
  from datetime import timedelta

  from app import remote_project_access
  from app.timeutil import now_naive_utc

  invite = _accepted_invite(db)
  claims = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
  remote_project_access.store_token(invite.id, f"h.{claims}.s")
  db.expire_all()
  stored = db.get(models.ReceivedProjectInvite, invite.id).access_expires_at
  assert now_naive_utc() < stored <= now_naive_utc() + timedelta(days=31)


def test_being_removed_by_the_host_ends_its_relay(client, db, monkeypatch):
  import asyncio
  from datetime import timedelta

  import httpx

  from app import remote_project_access
  from app.timeutil import now_naive_utc

  _relay_reaches_the_provider(monkeypatch)
  grant, secret = _grant(db)
  invite = _invite_of(db, grant)
  invite.access_expires_at = now_naive_utc() + timedelta(days=5)
  db.commit()
  ticket = _ask_ticket(client, secret).json()["ticket"]

  async def removed(method, url, **_):
    return httpx.Response(401, json={"detail": "Project access has been revoked."})

  monkeypatch.setattr(remote_project_access, "federation_request", removed)
  asyncio.run(remote_project_access.renew_due())
  db.expire_all()
  assert db.get(models.ReceivedProjectInvite, invite.id).access_expires_at <= now_naive_utc()
  assert _ask_ticket(client, secret).status_code == 403
  assert client.post(f"/api/agent-relay/{ticket}/v1/messages", json={}).status_code == 403


def test_an_unreachable_host_does_not_end_access(db, monkeypatch):
  import asyncio
  from datetime import timedelta

  import httpx

  from app import remote_project_access

  invite = _accepted_invite(db, expires_in=timedelta(days=5))
  before = invite.access_expires_at

  async def down(method, url, **_):
    return httpx.Response(503, json={})

  monkeypatch.setattr(remote_project_access, "federation_request", down)
  asyncio.run(remote_project_access.renew_due())
  db.expire_all()
  assert db.get(models.ReceivedProjectInvite, invite.id).access_expires_at == before


def test_relay_route_refuses_an_unknown_ticket(client):
  response = client.post("/api/agent-relay/not-a-ticket/v1/messages", json={})
  assert response.status_code == 403


def test_removing_the_project_stops_the_host_and_its_runs(client, auth, db, monkeypatch):
  _relay_reaches_the_provider(monkeypatch)
  grant, secret = _grant(db)
  invite = _invite_of(db, grant)
  ticket = _ask_ticket(client, secret).json()["ticket"]
  assert client.post(f"/api/agent-relay/{ticket}/v1/messages", json={}).status_code == 200

  assert client.delete(f"/api/project-invites/{invite.id}", headers=auth).status_code == 204
  db.expire_all()
  assert db.query(models.AgentRelayGrant).count() == 0
  assert db.query(models.AgentRelayTicket).count() == 0
  # The host's secret no longer asks for tickets, and the run in progress stops.
  assert _ask_ticket(client, secret).status_code == 403
  assert client.post(f"/api/agent-relay/{ticket}/v1/messages", json={}).status_code == 403


def _commits_on_the_event_loop(send):
  """Run ``send``; report every commit made while an event loop was running
  in its thread."""
  import asyncio

  from sqlalchemy import event
  from sqlalchemy.orm import Session

  on_loop = []

  def record(_session):
    try:
      asyncio.get_running_loop()
    except RuntimeError:
      return
    on_loop.append(True)

  event.listen(Session, "before_commit", record)
  try:
    result = send()
  finally:
    event.remove(Session, "before_commit", record)
  return result, on_loop


def test_a_model_request_counts_itself_off_the_event_loop(client, db, monkeypatch):
  # Every model request commits its count; on the loop that commit would stall
  # every other request and stream while it waits for the database.
  _relay_reaches_the_provider(monkeypatch)
  _grant_row, secret = _grant(db)
  ticket = _ask_ticket(client, secret).json()["ticket"]

  response, on_loop = _commits_on_the_event_loop(
    lambda: client.post(f"/api/agent-relay/{ticket}/v1/messages", json={}),
  )

  assert response.status_code == 200, response.text
  assert on_loop == []
  db.expire_all()
  assert db.get(models.AgentRelayTicket, ticket).requests == 1


def test_removing_an_earlier_invitation_to_a_project_keeps_the_current_relay(client, auth, db):
  from datetime import timedelta

  earlier = _accepted_invite(db, accepted_ago=timedelta(days=1))
  grant, _secret = _grant(db)
  assert client.delete(f"/api/project-invites/{earlier.id}", headers=auth).status_code == 204
  db.expire_all()
  assert db.query(models.AgentRelayGrant).count() == 1
  # Removing the invitation that registered it ends it.
  assert client.delete(f"/api/project-invites/{grant.invite_id}", headers=auth).status_code == 204
  db.expire_all()
  assert db.query(models.AgentRelayGrant).count() == 0


def test_expired_access_stops_the_host_and_its_runs(client, db, monkeypatch):
  from datetime import timedelta

  from app.timeutil import now_naive_utc

  _relay_reaches_the_provider(monkeypatch)
  grant, secret = _grant(db)
  invite = _invite_of(db, grant)
  ticket = _ask_ticket(client, secret).json()["ticket"]

  invite.access_expires_at = now_naive_utc() - timedelta(minutes=1)
  db.commit()
  assert _ask_ticket(client, secret).status_code == 403
  refused = client.post(f"/api/agent-relay/{ticket}/v1/messages", json={})
  assert refused.status_code == 403
  assert "no longer relays" in refused.json()["error"]["message"]


def test_a_grant_is_current_only_under_the_invitation_that_registered_it(client, db):
  grant, secret = _grant(db)
  db.delete(_invite_of(db, grant))
  # Neither another project's invitation nor another invitation to the same
  # project keeps it.
  _accepted_invite(db, remote_project_id="another-project")
  _accepted_invite(db)
  db.commit()
  assert _ask_ticket(client, secret).status_code == 403


# --- the host's Möbius: registration and the gateway ------------------------

def test_registration_stores_the_relay(client, auth, db, monkeypatch):
  from app.routes import project_agent_relay

  monkeypatch.setattr(project_agent_relay, "validate_url_safe", lambda url: (url, "", ""))
  project = _project(client, auth)
  member = _member(db, project["id"])
  from app import auth as tokens

  owner = db.query(models.Owner).first()
  token = tokens.create_project_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch,
    project_id=project["id"], member_id=member.id, member_epoch=0,
  )
  response = client.post(
    f"/api/projects/{project['id']}/agent-relay",
    json={"url": "https://guest.example", "secret": "s" * 40},
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code == 200, response.text
  db.expire_all()
  stored = db.get(models.ProjectMember, member.id)
  assert stored.relay_url == "https://guest.example"
  assert stored.relay_secret_sealed


def test_registration_refuses_the_owner(client, auth, db):
  project = _project(client, auth)
  response = client.post(
    f"/api/projects/{project['id']}/agent-relay",
    json={"url": "https://guest.example", "secret": "s" * 40},
    headers=auth,
  )
  assert response.status_code == 403


def test_registration_refuses_a_bad_url(client, auth, db):
  project = _project(client, auth)
  member = _member(db, project["id"])
  from app import auth as tokens

  owner = db.query(models.Owner).first()
  token = tokens.create_project_collaborator_token(
    owner_username=owner.username, owner_epoch=owner.token_epoch,
    project_id=project["id"], member_id=member.id, member_epoch=0,
  )
  response = client.post(
    f"/api/projects/{project['id']}/agent-relay",
    json={"url": "http://guest.example", "secret": "s" * 40},
    headers={"Authorization": f"Bearer {token}"},
  )
  assert response.status_code == 422


def test_gateway_forwards_a_guest_run_to_the_guest(client, auth, db, monkeypatch):
  project = _project(client, auth)
  member = _member(db, project["id"])
  chat = _guest_chat(db, project["id"], member)
  from app.routes.project_handle_invites import _seal

  member.relay_url = "https://guest.example"
  member.relay_secret_sealed = _seal("s" * 40)
  db.commit()

  async def fake_ticket(url, secret, run, provider, chat_id):
    assert url == "https://guest.example"
    assert secret == "s" * 40
    assert chat_id == chat.id
    return "ticket-1"

  monkeypatch.setattr(agent_gateway, "_relay_ticket", fake_ticket)
  _resolve_to(monkeypatch, _PUBLIC_IP)
  key = AgentKey(
    app_id=0, role="edit", tools=frozenset({"ask", "web"}), provider="claude",
    chat=chat.id, run="run-1", project=project["id"],
  )
  import asyncio

  upstream = asyncio.run(
    agent_gateway.upstream(key, "v1/messages", "", {}, data_dir="/tmp")
  )
  # Sent to the address checked just now, as the guest's host name.
  assert upstream.url == f"https://{_PUBLIC_IP}/api/agent-relay/ticket-1/v1/messages"
  assert upstream.host_header == "guest.example"
  assert upstream.sni_hostname == "guest.example"
  assert "Authorization" not in upstream.headers


_PUBLIC_IP = "93.184.216.34"


def _resolve_to(monkeypatch, address):
  import socket

  def getaddrinfo(host, port, *_args, **_kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 0))]

  monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def _guest_run(client, auth, db, monkeypatch):
  from app.routes.project_handle_invites import _seal

  project = _project(client, auth)
  member = _member(db, project["id"])
  chat = _guest_chat(db, project["id"], member)
  member.relay_url = "https://guest.example"
  member.relay_secret_sealed = _seal("s" * 40)
  db.commit()

  async def fake_ticket(url, secret, run, provider, chat_id):
    return "ticket-1"

  monkeypatch.setattr(agent_gateway, "_relay_ticket", fake_ticket)
  return AgentKey(
    app_id=0, role="edit", tools=frozenset({"ask"}), provider="claude",
    chat=chat.id, run="run-1", project=project["id"],
  )


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254"])
def test_a_relay_name_now_pointing_inside_is_refused(client, auth, db, monkeypatch, address):
  import asyncio

  key = _guest_run(client, auth, db, monkeypatch)
  # Checked when registered; resolves to an internal address by the time a run asks.
  _resolve_to(monkeypatch, address)
  with pytest.raises(agent_gateway.GatewayError) as refused:
    asyncio.run(agent_gateway.upstream(key, "v1/messages", "", {}, data_dir="/tmp"))
  assert refused.value.status == 502
  assert refused.value.message == agent_gateway.RELAY_UNREACHABLE


def test_the_relay_request_goes_to_the_pinned_address(client, auth, db, monkeypatch):
  import asyncio

  import httpx

  from app.routes import agent_gateway as gateway_routes

  key = _guest_run(client, auth, db, monkeypatch)
  _resolve_to(monkeypatch, _PUBLIC_IP)
  upstream = asyncio.run(
    agent_gateway.upstream(key, "v1/messages", "", {"host": "evil.example"}, data_dir="/tmp")
  )

  real_client = httpx.AsyncClient
  seen, options = [], []

  def client_factory(**kwargs):
    options.append(kwargs.copy())
    return real_client(transport=httpx.MockTransport(handler), **kwargs)

  def handler(request):
    seen.append(request)
    return httpx.Response(200, json={"ok": True})

  monkeypatch.setattr(httpx, "AsyncClient", client_factory)

  async def send():
    reply = await gateway_routes._relay(upstream, b"{}", key=key, path="v1/messages", removed=[])
    async for _ in reply.body_iterator:
      pass
    return reply

  reply = asyncio.run(send())
  assert reply.status_code == 200
  assert seen[0].url.host == _PUBLIC_IP
  assert seen[0].headers["host"] == "guest.example"
  assert seen[0].extensions["sni_hostname"] == "guest.example"
  assert options[0]["trust_env"] is False
  assert options[0]["follow_redirects"] is False


@pytest.mark.parametrize("failure", ["ConnectError", "ConnectTimeout"])
def test_an_unreachable_relay_does_not_say_why(client, auth, db, monkeypatch, failure):
  import asyncio
  import json

  import httpx

  from app.routes import agent_gateway as gateway_routes

  key = _guest_run(client, auth, db, monkeypatch)
  _resolve_to(monkeypatch, _PUBLIC_IP)
  upstream = asyncio.run(
    agent_gateway.upstream(key, "v1/messages", "", {}, data_dir="/tmp")
  )
  real_client = httpx.AsyncClient

  def handler(request):
    raise getattr(httpx, failure)("nope", request=request)

  monkeypatch.setattr(
    httpx, "AsyncClient",
    lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
  )
  reply = asyncio.run(
    gateway_routes._relay(upstream, b"{}", key=key, path="v1/messages", removed=[])
  )
  assert reply.status_code == 502
  assert json.loads(reply.body)["error"]["message"] == agent_gateway.RELAY_UNREACHABLE


def test_gateway_leaves_a_non_guest_run_alone(db, monkeypatch):
  key = AgentKey(
    app_id=0, role="edit", tools=frozenset(), provider="claude",
    chat="no-such-chat", run="run-1", project="p",
  )
  assert agent_gateway._relay_member(key.chat) is None


def test_register_with_host_sends_the_secret(db, monkeypatch):
  import asyncio

  import httpx


  seen = {}

  async def fake(method, url, *, json=None, headers=None, timeout_seconds=10.0, **_):
    seen.update(url=url, json=json, headers=headers)
    return httpx.Response(200, json={"ok": True})

  monkeypatch.setattr(agent_relay, "federation_request", fake)
  invite = _accepted_invite(db)
  ok = asyncio.run(agent_relay.register_with_host(invite.id, "peer.example", "proj-1", "tok"))
  assert ok is True
  assert seen["url"] == "https://peer.example/api/projects/proj-1/agent-relay"
  assert seen["headers"]["Authorization"] == "Bearer tok"
  assert seen["json"]["secret"]
  assert agent_relay.grant_for_secret(db, seen["json"]["secret"]) is not None


def test_register_with_host_records_the_secret_off_the_event_loop(db, monkeypatch):
  import asyncio

  import httpx

  async def accepted(method, url, **_):
    return httpx.Response(200, json={"ok": True})

  monkeypatch.setattr(agent_relay, "federation_request", accepted)
  invite_id = _accepted_invite(db).id
  ok, on_loop = _commits_on_the_event_loop(
    lambda: asyncio.run(agent_relay.register_with_host(invite_id, "peer.example", "proj-1", "tok")),
  )
  assert ok is True
  assert on_loop == []
  assert db.query(models.AgentRelayGrant).count() == 1


def test_register_with_host_keeps_the_old_secret_when_the_host_refuses(db, monkeypatch):
  import asyncio

  import httpx


  grant, _secret = _grant(db, "a" * 40)

  async def refused(method, url, **_):
    return httpx.Response(503, json={})

  monkeypatch.setattr(agent_relay, "federation_request", refused)
  ok = asyncio.run(agent_relay.register_with_host(grant.invite_id, "peer.example", "proj-1", "tok"))
  assert ok is False
  db.expire_all()
  assert agent_relay.grant_for_secret(db, "a" * 40) is not None


# --- the host's Möbius: whose subscription carries a guest's run ------------

def test_a_handle_guest_without_a_relay_is_refused_not_billed_to_the_host(client, auth, db):
  project = _project(client, auth)
  member = _member(db, project["id"])
  chat = _guest_chat(db, project["id"], member)
  with pytest.raises(agent_gateway.GatewayError) as refused:
    agent_gateway._relay_member(chat.id)
  assert refused.value.status == 403
  assert "own AI subscription" in refused.value.message


def test_a_link_guest_runs_on_the_hosts_subscription(client, auth, db):
  project = _project(client, auth)
  member = _member(db, project["id"], handle=None)
  chat = _guest_chat(db, project["id"], member)
  assert agent_gateway._relay_member(chat.id) is None


def _link_member(client, auth):
  from urllib.parse import urlsplit

  project = _project(client, auth)["id"]
  invite = client.post(
    f"/api/projects/{project}/invites", headers=auth,
    json={"invitee_name": "Sam"},
  ).json()
  body = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": "Sam",
  }).json()
  return project, body["member_id"], {"Authorization": f"Bearer {body['access_token']}"}


def test_a_handle_guest_has_chats_only_once_their_relay_is_registered(client, auth, db):
  from app.routes.project_handle_invites import _seal

  project, member_id, headers = _link_member(client, auth)
  assert client.get(f"/api/projects/{project}/guest-chats", headers=headers).status_code == 200

  member = db.get(models.ProjectMember, member_id)
  member.handle = "sam"
  db.commit()
  refused = client.get(f"/api/projects/{project}/guest-chats", headers=headers)
  assert refused.status_code == 403
  assert "own AI subscription" in refused.json()["detail"]

  member.relay_url = "https://guest.example"
  member.relay_secret_sealed = _seal("s" * 40)
  db.commit()
  assert client.get(f"/api/projects/{project}/guest-chats", headers=headers).status_code == 200


def test_a_host_starts_a_bounded_number_of_runs_at_a_time(db, monkeypatch):
  from datetime import timedelta

  from app.timeutil import now_naive_utc

  monkeypatch.setattr(agent_relay, "MAX_NEW_TICKETS", 2)
  grant, _secret = _grant(db)
  first = agent_relay.create_ticket(db, grant, run="run-1", provider="claude", chat="chat-1")
  agent_relay.create_ticket(db, grant, run="run-2", provider="claude", chat="chat-1")
  db.commit()
  with pytest.raises(agent_relay.TooManyTickets):
    agent_relay.create_ticket(db, grant, run="run-3", provider="claude", chat="chat-1")
  # Runs started earlier stop counting once the window passes, though their
  # tickets are still live.
  first.created_at = now_naive_utc() - agent_relay.TICKET_RATE_WINDOW - timedelta(minutes=1)
  db.commit()
  agent_relay.create_ticket(db, grant, run="run-3", provider="claude", chat="chat-1")
  assert agent_relay.ticket_allows(db, first) is True


def test_the_ticket_route_says_when_too_many_runs_started(client, db, monkeypatch):
  monkeypatch.setattr(agent_relay, "MAX_NEW_TICKETS", 1)
  _grant_row, secret = _grant(db)
  assert _ask_ticket(client, secret).status_code == 200
  assert _ask_ticket(client, secret).status_code == 429


def test_the_host_passes_the_guests_run_limit_on(monkeypatch):
  import asyncio

  import httpx

  async def busy(method, url, **_):
    return httpx.Response(429, json={"detail": "Too many runs"})

  monkeypatch.setattr("app.federation_transport.federation_request", busy)
  with pytest.raises(agent_gateway.GatewayError) as refused:
    asyncio.run(agent_gateway._relay_ticket("https://guest.example", "s" * 40, "run-busy", "claude", "chat-1"))
  assert refused.value.status == 429
  assert refused.value.message == agent_gateway.RELAY_BUSY


def test_the_guest_says_which_refusal_a_message_lifts(client, db):
  _grant_row, secret = _grant(db)
  idle = _ask_ticket(client, secret, chat="another-chat")
  assert idle.status_code == 403
  assert idle.json()["detail"]["code"] == agent_relay.OWNER_INACTIVE
  unknown = _ask_ticket(client, "not-the-secret")
  assert unknown.status_code == 403
  assert not isinstance(unknown.json()["detail"], dict)


@pytest.mark.parametrize("run, detail, message", [
  ("run-idle", {"code": agent_relay.OWNER_INACTIVE, "message": "not lately"}, agent_gateway.RELAY_IDLE),
  # An unknown or ended grant, and every refusal from an older guest.
  ("run-refused", "This Möbius does not relay for that host.", agent_gateway.RELAY_REFUSED),
])
def test_the_host_says_to_send_a_message_only_when_that_reopens_the_relay(monkeypatch, run, detail, message):
  import asyncio

  import httpx

  async def refused(method, url, **_):
    return httpx.Response(403, json={"detail": detail})

  monkeypatch.setattr("app.federation_transport.federation_request", refused)
  with pytest.raises(agent_gateway.GatewayError) as error:
    asyncio.run(agent_gateway._relay_ticket("https://guest.example", "s" * 40, run, "claude", "chat-1"))
  assert error.value.status == 403
  assert error.value.message == message


def test_the_host_names_the_guests_chat_when_it_asks_for_a_ticket(monkeypatch):
  import asyncio

  import httpx

  asked = []

  async def answer(method, url, *, json=None, **_):
    asked.append(json)
    return httpx.Response(200, json={"ticket": "ticket-1"})

  monkeypatch.setattr("app.federation_transport.federation_request", answer)
  ticket = asyncio.run(
    agent_gateway._relay_ticket("https://guest.example", "s" * 40, "run-named", "claude", "chat-7")
  )
  assert ticket == "ticket-1"
  assert asked == [{"run": "run-named", "provider": "claude", "chat": "chat-7"}]


def test_an_unconfirmed_relay_is_registered_later(db, monkeypatch):
  import asyncio
  from datetime import timedelta

  unconfirmed = _accepted_invite(db, "proj-1", "peer.example")
  confirmed = _accepted_invite(db, "proj-2", "other.example")
  agent_relay.set_grant_secret(db, confirmed, "s" * 40)
  # A relay confirmed only under an earlier invitation to a project the
  # owner has since rejoined is registered again under the current one.
  earlier = _accepted_invite(db, "proj-3", "third.example", accepted_ago=timedelta(days=1))
  agent_relay.set_grant_secret(db, earlier, "e" * 40)
  rejoined = _accepted_invite(db, "proj-3", "third.example")
  db.commit()

  calls = []

  async def register(invite_id, host, project_id, token):
    calls.append((invite_id, host, project_id, token))
    return True

  monkeypatch.setattr(agent_relay, "register_with_host", register)
  asyncio.run(agent_relay.register_missing())
  assert sorted(calls) == sorted([
    (unconfirmed.id, "peer.example", "proj-1", "tok-peer.example"),
    (rejoined.id, "third.example", "proj-3", "tok-third.example"),
  ])


def test_a_late_registration_under_an_earlier_invitation_changes_nothing(db, monkeypatch):
  """An answer the host sent for an earlier membership's registration, arriving
  after the owner rejoined, neither replaces nor adds a grant: the relay stays
  the one the current invitation registered."""
  import asyncio
  from datetime import timedelta

  import httpx

  earlier = _accepted_invite(db, accepted_ago=timedelta(days=1))
  grant, secret = _grant(db)

  async def accepted(method, url, **_):
    return httpx.Response(200, json={"ok": True})

  monkeypatch.setattr(agent_relay, "federation_request", accepted)
  assert asyncio.run(agent_relay.register_with_host(earlier.id, "peer.example", "proj-1", "tok")) is False
  db.expire_all()
  assert [row.id for row in db.query(models.AgentRelayGrant)] == [grant.id]
  assert agent_relay.grant_for_secret(db, secret).invite_id == grant.invite_id


def test_grants_from_before_they_named_their_invitation_are_bound_on_upgrade(db):
  """A grant made before it was bound to an invitation is bound once, to its
  project's latest accepted invitation; with none it stays unbound, which
  keeps nothing open."""
  from datetime import timedelta

  from app import schema_migrations
  from app.database import engine

  _accepted_invite(db, accepted_ago=timedelta(days=1))
  latest = _accepted_invite(db)
  _accepted_invite(db, remote_project_id="another-project")

  def legacy(project, secret):
    row = models.AgentRelayGrant(
      id=str(uuid.uuid4()), host="peer.example", remote_project_id=project,
      secret_hash=agent_relay._hash(secret),
    )
    db.add(row)
    return row

  bound, orphan = legacy("proj-1", "a" * 40), legacy("gone-project", "b" * 40)
  db.commit()

  def bind():
    schema_migrations._bind_agent_relay_grants_to_invites(engine)
    db.expire_all()
    return db.get(models.AgentRelayGrant, bound.id).invite_id, db.get(models.AgentRelayGrant, orphan.id).invite_id

  assert bind() == (latest.id, None)
  # Running again (a retry after a crash) moves nothing.
  assert bind() == (latest.id, None)


def test_a_handle_members_chat_pays_its_own_way(client, auth, db):
  project = _project(client, auth)
  by_handle = _guest_chat(db, project["id"], _member(db, project["id"]))
  by_link = _guest_chat(db, project["id"], _member(db, project["id"], handle=None))
  # The host's own sign-in plays no part in a run the guest pays for.
  assert agent_relay.pays_own_way(by_handle.id) is True
  assert agent_relay.pays_own_way(by_link.id) is False
  assert agent_relay.pays_own_way("an-owner-chat") is False


def test_a_guests_chat_is_summarized_through_their_own_mobius(client, auth, db, monkeypatch):
  """Condensing or recovering a guest's chat asks the model through the
  guest's Möbius, never with this Möbius's login."""
  from app import compaction
  from app.agent_roles import codex_model_at
  from app.routes.project_handle_invites import _seal

  project = _project(client, auth)
  member = _member(db, project["id"])
  chat = _guest_chat(db, project["id"], member)
  member.relay_url = "https://guest.example"
  member.relay_secret_sealed = _seal("s" * 40)
  db.commit()
  _resolve_to(monkeypatch, _PUBLIC_IP)
  asked = []

  async def fake_ticket(url, secret, run, provider, chat_id):
    asked.append((url, run.split(":")[0], provider, chat_id))
    return "ticket-9"

  monkeypatch.setattr(agent_gateway, "_relay_ticket", fake_ticket)
  turns = []

  async def fake_turn(prompt, **kwargs):
    turns.append(kwargs)
    return "## Summary\nok\n"

  monkeypatch.setattr(compaction, "_run_provider_summarize_turn", fake_turn)
  monkeypatch.setattr(compaction, "_validated_briefing", lambda text: text)
  def no_host_login(_pid):
    raise AssertionError("this Möbius's login was consulted")

  monkeypatch.setattr("app.providers.get_provider", no_host_login)
  import asyncio

  asyncio.run(compaction.summarize_chat(
    [{"role": "user", "content": "hello"}], data_dir="/tmp", provider_id="claude", chat_id=chat.id,
  ))
  assert asked == [("https://guest.example", "summary", "claude", chat.id)]
  assert turns and all(t["relay"] == "https://guest.example/api/agent-relay/ticket-9" for t in turns)

  # Codex reaches the same address, with no login of this Möbius in its settings.
  overrides = codex_model_at(['model_reasoning_summary="auto"'], "https://guest.example/r/v1", "MOBIUS_RELAY_KEY")
  assert 'model_provider="mobius_gateway"' in overrides
  assert 'model_providers.mobius_gateway.base_url="https://guest.example/r/v1"' in overrides
  env = compaction._relay_claude_env("https://guest.example/r", "/tmp/empty")
  assert env["ANTHROPIC_BASE_URL"] == "https://guest.example/r"
  assert env["CLAUDE_CONFIG_DIR"] == "/tmp/empty"


@pytest.mark.parametrize("address", ["127.0.0.1", "169.254.169.254"])
def test_a_summary_is_refused_when_the_relay_name_now_points_inside(client, auth, db, monkeypatch, address):
  """A summary's CLI connects to the relay itself, so its address is checked
  again before it is handed out, as a run's is."""
  import asyncio

  from app.routes.project_handle_invites import _seal

  project = _project(client, auth)
  member = _member(db, project["id"])
  chat = _guest_chat(db, project["id"], member)
  member.relay_url = "https://guest.example"
  member.relay_secret_sealed = _seal("s" * 40)
  db.commit()

  async def no_ticket(*_):
    raise AssertionError("asked the relay for a ticket")

  monkeypatch.setattr(agent_gateway, "_relay_ticket", no_ticket)
  _resolve_to(monkeypatch, address)
  with pytest.raises(agent_gateway.GatewayError) as refused:
    asyncio.run(agent_gateway.summary_relay(chat.id, "claude"))
  assert refused.value.status == 502
  assert refused.value.message == agent_gateway.RELAY_UNREACHABLE


def test_a_link_guests_or_owners_chat_is_summarized_with_this_mobiuss_login(client, auth, db, monkeypatch):
  import asyncio
  from app import compaction

  project = _project(client, auth)
  link_chat = _guest_chat(db, project["id"], _member(db, project["id"], handle=None))
  checked = []

  class Provider:
    def check_auth(self, _data_dir):
      checked.append(True)

    async def ensure_auth(self, _data_dir):
      return None

  monkeypatch.setattr("app.providers.get_provider", lambda _pid: Provider())
  for chat_id in (link_chat.id, None):
    assert asyncio.run(compaction._summary_access("claude", "/tmp", chat_id)) is None
  assert len(checked) == 2
