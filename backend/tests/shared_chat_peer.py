"""A second, fully separate Möbius for the shared-chat tests: run as a script.

Its own process, data directory, database and secret key; nothing is shared
with the test process but loopback TCP. The account directory and the peer
addresses come from the environment, since a test cannot patch another
process:

  PEER_PORT        the port to listen on
  PEER_OWN_HANDLE  this owner's @handle
  PEER_DIRECTORY   JSON {handle: [host, ...]}
  PEER_ROUTES      JSON {host: "http://127.0.0.1:<port>"}; any other host is
                   unreachable
  PEER_NO_RUNS     "1" to queue every send instead of starting an agent run
  PEER_NOTE        what this owner's agent first tells everyone in a shared chat
  PEER_SAYS        and what it then answers every turn with, after one step,
                   instead of a provider. The server's jobs that post it
                   to a chat shared with them (own_agent_chats) and take its
                   turns in a shared task (shared_task_seats) then run too.

On start it makes its owner and writes a sign-in token to
``$DATA_DIR/owner-token`` before it serves.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx  # noqa: E402
import uvicorn  # noqa: E402

ROUTES = json.loads(os.environ["PEER_ROUTES"])
DIRECTORY = json.loads(os.environ["PEER_DIRECTORY"])
OWN_HANDLE = os.environ["PEER_OWN_HANDLE"]


def _local(url: str) -> str:
  parts = urlsplit(url)
  base = ROUTES.get(parts.netloc)
  if base is None:
    raise httpx.ConnectError(f"{parts.netloc} is unreachable")
  local = urlsplit(base)
  return urlunsplit((local.scheme, local.netloc, parts.path, parts.query, ""))


async def federation_request(method, url, *, json=None, content=None, params=None, headers=None,
                             timeout_seconds=10.0, **_):
  async with httpx.AsyncClient(timeout=timeout_seconds) as client:
    response = await client.request(method, _local(url), json=json, content=content,
                                    params=params, headers=headers)
    await response.aread()
    return response


@contextlib.asynccontextmanager
async def federation_stream(method, url, *, json=None, content=None, params=None, headers=None,
                            timeout_seconds=10.0, **_):
  async with httpx.AsyncClient(timeout=timeout_seconds) as client:
    async with client.stream(method, _local(url), json=json, content=content,
                             params=params, headers=headers) as response:
      yield response


async def resolve_handle_hosts(_db, _owner_id, handle):
  from fastapi import HTTPException
  hosts = DIRECTORY.get(handle.lower().lstrip("@"))
  if hosts is None:
    raise HTTPException(404, "No one has claimed that mobius.you handle.")
  return hosts


async def owner_handle(_db, _owner):
  return OWN_HANDLE


def answer_with(text: str) -> None:
  """Every turn writes its note where it is offered, takes one step and says
  ``text``, reaching no provider."""
  from app import claude_sdk_runner, providers

  async def turn(*, bc, user_message, base_env, **_):
    if offered := re.search(r"/api/chat-invites/[^/\s]+/notes", user_message):
      async with httpx.AsyncClient(timeout=10) as client:
        posted = await client.post(f"http://127.0.0.1:{os.environ['PEER_PORT']}{offered[0]}", json={"note": os.environ["PEER_NOTE"]},
                                   headers={"Authorization": f"Bearer {base_env['AGENT_TOKEN']}"})
      posted.raise_for_status()
    bc.publish({"type": "tool_start", "tool": "Bash", "input": "the peer's own step", "tool_use_id": "step-1"})
    bc.publish({"type": "tool_end", "tool_use_id": "step-1"})
    bc.publish({"type": "text", "content": text})
    return {"session_id": "peer-session", "cost_usd": 0.0, "error": None}

  async def ready(_self, _data_dir):
    return None

  settings = Path(os.environ["DATA_DIR"]) / "shared/agent-settings.json"
  settings.parent.mkdir(parents=True, exist_ok=True)
  settings.write_text(json.dumps({"model": "claude-sonnet-4-6"}))
  claude_sdk_runner.run_claude_sdk_turn = turn
  claude_sdk_runner._resumable = lambda *_a, **_k: True
  providers.ClaudeProvider.check_auth = lambda _self, _data_dir: None
  providers.ClaudeProvider.ensure_auth = ready


def main() -> None:
  from app import auth, federation_transport, models
  from app.database import Base, SessionLocal, engine
  from app.routes import identity
  from app.schema_migrations import run_migrations
  # A new database, built as boot builds one (main.py).
  Base.metadata.create_all(bind=engine)
  run_migrations(engine)
  federation_transport.federation_request = federation_request
  federation_transport.federation_stream = federation_stream
  identity.resolve_handle_hosts = resolve_handle_hosts
  identity.owner_handle = owner_handle
  with SessionLocal() as db:
    owner = models.Owner(username=OWN_HANDLE, hashed_password=auth.hash_password("peer-password-123"))
    db.add(owner)
    db.commit()
    token = auth.create_access_token({"sub": owner.username}, token_epoch=owner.token_epoch)
  (Path(os.environ["DATA_DIR"]) / "owner-token").write_text(token)
  from app import chat_writer
  chat_writer.start_writer(SessionLocal)
  says = os.environ.get("PEER_SAYS")
  if says:
    answer_with(says)
  if os.environ.get("PEER_NO_RUNS") == "1":
    # A send queues instead of starting an agent run: a peer never reaches a
    # provider, its credentials or any spend.
    from app.routes import chats_stream
    chats_stream.is_chat_running = lambda _chat_id: True
  from app.main import app

  async def serve() -> None:
    jobs = []
    if says:
      from app import own_agent_chats, shared_task_seats
      jobs = [asyncio.create_task(job()) for job in (own_agent_chats.run_posts, shared_task_seats.run_seats)]
    await uvicorn.Server(uvicorn.Config(
      app, host="127.0.0.1", port=int(os.environ["PEER_PORT"]), lifespan="off",
      log_level="error", access_log=False,
    )).serve()
    for job in jobs:
      job.cancel()

  asyncio.run(serve())


if __name__ == "__main__":
  main()
