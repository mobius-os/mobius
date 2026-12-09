"""Async route handlers do not commit on the event loop.

Every request and stream shares one event loop. A SQLite commit waits up to
the busy timeout for the write lock, so a commit written directly in an
``async def`` handler can stall the whole server for seconds. A handler that
only does database work is a plain ``def`` (FastAPI runs it in a worker
thread); an async one puts its transaction in a sync function and awaits it
through ``settled.run_settled``.

``_KNOWN_LOOP_COMMITS`` lists the handlers that still commit on the loop.
It may only shrink: move a handler's transaction off the loop, then remove it
here.
"""
import ast
import asyncio
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from test_app_fixtures import create_local_app

_ROUTES = Path(__file__).resolve().parents[1] / "app" / "routes"
_ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "api_route"}

_KNOWN_LOOP_COMMITS = {
  "app_consent.py:accept_consent",
  "app_consent.py:revoke_consent",
  "apps.py:delete_app",
  "apps.py:delete_app_data",
  "apps.py:publish_hosted_app",
  "apps.py:recover_app",
  "apps.py:stop_hosted_app",
  "browser_access.py:add_account_recipient",
  "chats.py:patch_app_chat",
  "chats.py:recover_chat",
  "chats.py:start_scoped_app_chat",
  "connectors.py:oauth_callback",
  "connectors.py:oauth_clear_client",
  "connectors.py:oauth_disconnect",
  "connectors.py:oauth_gcloud_complete",
  "connectors.py:oauth_gcloud_reuse",
  "connectors.py:oauth_gcloud_set_project",
  "connectors.py:oauth_set_client",
  "connectors.py:patch_connector",
  "connectors.py:refresh_connector",
  "contribution_reviews.py:apply_chat_status_approval",
  "contribution_reviews.py:ask_chat_status_approval",
  "delegations.py:message_delegation",
  "google_connection.py:connect_google",
  "google_connection.py:disconnect_google",
  "identity.py:complete_link",
  "identity.py:start_link",
  "project_handle_invites.py:accept_received_invite",
  "project_handle_invites.py:receive_handle_invite",
  "project_handle_invites.py:send_handle_invite",
  "projects.py:create_project_artifact",
  "projects.py:create_project_chat",
  "projects.py:create_project_folder",
  "projects.py:delete_project",
  "projects.py:delete_project_artifact",
  "projects.py:delete_project_file",
  "projects.py:move_project_path",
  "projects.py:pull_project_git_remote",
  "projects.py:recover_project",
  "projects.py:unlink_project_chat",
  "settings.py:set_owner_timezone",
}


def _is_route(node: ast.AsyncFunctionDef) -> bool:
  return any(
    isinstance(decorator, ast.Call)
    and isinstance(decorator.func, ast.Attribute)
    and decorator.func.attr in _ROUTE_METHODS
    for decorator in node.decorator_list
  )


def _commits_directly(body) -> bool:
  """Whether a commit is written in this body, not in a nested function."""
  pending = list(body)
  while pending:
    node = pending.pop()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
      continue
    if (
      isinstance(node, ast.Call)
      and isinstance(node.func, ast.Attribute)
      and node.func.attr == "commit"
    ):
      return True
    pending.extend(ast.iter_child_nodes(node))
  return False


def _loop_commits(source: str, filename: str) -> set[str]:
  return {
    f"{filename}:{node.name}"
    for node in ast.parse(source).body
    if isinstance(node, ast.AsyncFunctionDef)
    and _is_route(node)
    and _commits_directly(node.body)
  }


def test_the_lint_sees_a_loop_commit_but_not_one_handed_to_a_worker():
  source = (
    "@router.patch('/a')\n"
    "async def on_loop(db):\n"
    "  async with lock:\n"
    "    db.commit()\n"
    "@router.patch('/b')\n"
    "async def in_worker(db):\n"
    "  def write():\n"
    "    db.commit()\n"
    "  await run_settled(write)\n"
    "@router.patch('/c')\n"
    "def threaded(db):\n"
    "  db.commit()\n"
  )
  assert _loop_commits(source, "x.py") == {"x.py:on_loop"}


def test_async_route_handlers_do_not_commit_on_the_event_loop():
  found = set()
  for path in sorted(_ROUTES.glob("*.py")):
    found |= _loop_commits(path.read_text(encoding="utf-8"), path.name)

  assert not found - _KNOWN_LOOP_COMMITS, (
    "These async route handlers commit on the event loop, where a commit "
    "waiting on the database stalls every request. Make the handler a plain "
    "def, or await its transaction through settled.run_settled: "
    f"{sorted(found - _KNOWN_LOOP_COMMITS)}"
  )
  assert not _KNOWN_LOOP_COMMITS - found, (
    "These handlers no longer commit on the event loop; remove them from "
    f"_KNOWN_LOOP_COMMITS: {sorted(_KNOWN_LOOP_COMMITS - found)}"
  )


def _commits_on_a_running_loop(send):
  """Run one request; report every commit made on the server's event loop."""
  on_loop = []

  def record(_session):
    try:
      asyncio.get_running_loop()
    except RuntimeError:
      return
    on_loop.append(True)

  event.listen(Session, "before_commit", record)
  try:
    response = send()
  finally:
    event.remove(Session, "before_commit", record)
  return response, on_loop


@pytest.mark.parametrize("save", [
  "rename_chat_put", "rename_chat_patch", "rename_app", "reset_app_icon",
  "report_app_badge",
])
def test_saves_commit_in_a_worker_not_on_the_event_loop(client, auth, save):
  chat_id = client.post("/api/chats", json={"title": "Before"}, headers=auth).json()["id"]
  app_id = create_local_app(client, auth, name="off-loop-saver")["id"]
  send = {
    "rename_chat_put": lambda: client.put(
      f"/api/chats/{chat_id}", json={"title": "After"}, headers=auth,
    ),
    "rename_chat_patch": lambda: client.patch(
      f"/api/chats/{chat_id}", json={"title": "After"}, headers=auth,
    ),
    "rename_app": lambda: client.patch(
      f"/api/apps/{app_id}", json={"name": "Renamed"}, headers=auth,
    ),
    "reset_app_icon": lambda: client.put(
      f"/api/apps/{app_id}/icon", content=b"", headers=auth,
    ),
    "report_app_badge": lambda: client.put(
      f"/api/apps/{app_id}/badge", json={"count": 3}, headers=auth,
    ),
  }[save]

  response, on_loop = _commits_on_a_running_loop(send)

  assert response.status_code < 300, response.text
  assert on_loop == [], f"{save} committed on the event loop"
