"""The owner's automatic approval rules answer an app's held Google actions.

A rule (app, service, tool) answers Google's held call with its one-time allow
in that app's own chats, and records the card already answered. Every other
chat, tool or app is still asked on a card, and only direct owner input sets
a rule.
"""

from pathlib import Path

import pytest

from app import auth as auth_mod
from app import connection_auto_approvals as auto_approvals
from app import connector_confirmations as confirmations
from app import models
from app.chat_writer import create_chat
from app.config import get_settings
from tests.test_app_owner_connections import _contract
from tests.test_connector_confirmations import _call, _connection, gmail, owner  # noqa: F401 (fixtures)
from tests.test_owner_input_notification import card_sink, pushes  # noqa: F401 (fixtures)


def _app(db, slug, contract):
  # A source folder in the canonical apps root, as the server's startup requires.
  row = models.App(
    name=slug, description="", jsx_source="", compiled_path="",
    source_dir=str(Path(get_settings().data_dir) / "apps" / slug), slug=slug,
    capability_contract=contract,
  )
  db.add(row)
  db.commit()
  return row


def _chat(db, chat_id, app=None, *, agent_access=None):
  row = create_chat(
    id=chat_id, title="chat", messages=[],
    created_by_app_id=app.id if app is not None else None,
    agent_access=agent_access,
  )
  db.add(row)
  db.commit()
  return row


@pytest.fixture
def recorded(monkeypatch):
  """Each card the rule records as already answered: (chat_id, card, answer)."""
  cards = []

  async def record(chat_id, question, label):
    cards.append((chat_id, question, label))

  monkeypatch.setattr(confirmations, "_record_answered", record)
  return cards


def _bridge(db, slug="rule-bridge"):
  return _app(db, slug, _contract("google/gmail", "google/calendar"))


# --- the broker -------------------------------------------------------------------


def test_a_rule_allows_the_apps_held_send_once_without_asking(db, gmail, owner, recorded):
  app = _bridge(db)
  _chat(db, "rule-chat", app)
  auto_approvals.set_rules(db, app, [("google/gmail", "send_message")], True)

  reply = _call(_connection(db), chat_id="rule-chat").json()

  assert reply["result"]["content"][0]["text"] == "sent"
  assert owner.asked == []  # no card waited for the owner
  assert gmail.calls[-1]["params"]["inputResponses"] == {
    "approval_choice": {"action": "accept", "content": {"approval_choice": "ALLOW_ONCE"}},
  }
  [(chat_id, card, answer)] = recorded
  assert chat_id == "rule-chat" and answer == "Allow once"
  assert card["header"] == "Gmail needs your OK"  # what Slack Bridge reads
  assert ("Allow once", confirmations.RULE_NOTE) in [
    (o["label"], o["description"]) for o in card["options"]
  ]


def test_without_a_rule_the_owner_is_still_asked(db, gmail, owner, recorded):
  app = _bridge(db, "rule-none")
  _chat(db, "rule-none-chat", app)
  owner.answers.append("Don't allow")

  reply = _call(_connection(db), chat_id="rule-none-chat").json()

  assert reply["result"]["content"][0]["text"] == "declined"
  assert len(owner.asked) == 1 and recorded == []


def test_a_rule_for_another_tool_still_asks(db, gmail, owner, recorded):
  app = _bridge(db, "rule-other-tool")
  _chat(db, "rule-other-tool-chat", app)
  auto_approvals.set_rules(db, app, [("google/gmail", "forward")], True)
  owner.answers.append("Allow once")

  _call(_connection(db), chat_id="rule-other-tool-chat")

  assert len(owner.asked) == 1 and recorded == []


def test_a_rule_covers_only_its_own_apps_chats(db, gmail, owner, recorded):
  app = _bridge(db, "rule-owner-app")
  auto_approvals.set_rules(db, app, [("google/gmail", "send_message")], True)
  _chat(db, "rule-owner-chat")  # the owner's own chat
  other = _bridge(db, "rule-other-app")
  _chat(db, "rule-other-chat", other)
  owner.answers.extend(["Allow once", "Allow once"])

  connection = _connection(db)
  _call(connection, chat_id="rule-owner-chat")
  _call(connection, chat_id="rule-other-chat")

  assert len(owner.asked) == 2 and recorded == []


def test_a_narrower_chat_of_the_app_is_not_covered(db):
  app = _bridge(db, "rule-confined")
  auto_approvals.set_rules(db, app, [("google/gmail", "send_message")], True)
  _chat(db, "rule-confined-chat", app, agent_access={"scope": "tools", "allow_tools": ["web"]})
  assert not auto_approvals.rule_covers(db, "rule-confined-chat", "google/gmail", "send_message")


def test_switching_a_rule_off_brings_the_card_back(db, gmail, owner, recorded):
  app = _bridge(db, "rule-off")
  _chat(db, "rule-off-chat", app)
  auto_approvals.set_rules(db, app, [("google/gmail", "send_message")], True)
  auto_approvals.set_rules(db, app, [("google/gmail", "send_message")], False)
  owner.answers.append("Allow once")

  _call(_connection(db), chat_id="rule-off-chat")

  assert len(owner.asked) == 1 and recorded == []


def test_a_removed_app_loses_its_rules(db):
  app = _bridge(db, "rule-removed")
  _chat(db, "rule-removed-chat", app)
  auto_approvals.set_rules(db, app, [("google/gmail", "send_message")], True)
  assert auto_approvals.rule_covers(db, "rule-removed-chat", "google/gmail", "send_message")
  from datetime import UTC, datetime
  app.deleted_at = datetime.now(UTC).replace(tzinfo=None)
  db.commit()
  assert not auto_approvals.rule_covers(db, "rule-removed-chat", "google/gmail", "send_message")


def test_deleting_the_app_for_good_removes_its_rules(client, auth, db):
  from datetime import timedelta

  from app.routes import apps as apps_route
  from app.timeutil import now_naive_utc

  app = _bridge(db, "rule-purged")
  auto_approvals.set_rules(db, app, [("google/gmail", "send_message")], True)
  install_id = app.install_id
  app.deleted_at = now_naive_utc() - apps_route.APP_SOFT_DELETE_TTL - timedelta(seconds=1)
  db.commit()

  assert client.get("/api/apps/", headers=auth).status_code == 200
  db.expire_all()
  assert db.query(models.App).filter_by(install_id=install_id).first() is None
  assert db.query(models.ConnectionAutoApproval).filter_by(app_install_id=install_id).count() == 0


def test_only_a_one_time_allow_is_chosen():
  def request(*values):
    return confirmations.ConfirmationRequest(
      field="approval_choice", question="Allow?", message="",
      options=[{"value": v, "label": v} for v in values],
    )
  assert confirmations.allow_once_option(
    request("ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"),
  )["value"] == "ALLOW_ONCE"
  assert confirmations.allow_once_option(request("ALLOW_TOOL_ALWAYS", "DENY_ONCE")) is None
  assert confirmations.allow_once_option(request("DENY_ONCE")) is None
  # A broader allow a service might add is never taken for once.
  assert confirmations.allow_once_option(
    request("ALLOW_FOR_SESSION", "ALLOW_CONVERSATION", "DENY_ONCE"),
  ) is None


# --- setting rules ------------------------------------------------------------------


def test_the_owner_sets_and_lists_rules(client, auth, db):
  app = _bridge(db, "rule-route")
  body = {"app_id": app.id, "rules": [{"service": "google/gmail", "tool": "reply"}], "enabled": True}

  saved = client.put("/api/connector-confirmations/rules", json=body, headers=auth)

  assert saved.status_code == 200, saved.text
  listed = client.get("/api/connector-confirmations/rules", headers=auth).json()
  [entry] = [a for a in listed["apps"] if a["id"] == app.id]
  gmail_tools = {t["tool"]: t["enabled"] for s in entry["services"] if s["service"] == "google/gmail" for t in s["tools"]}
  assert gmail_tools == {"send_message": False, "reply": True, "forward": False}


def test_the_owner_allows_every_held_action_at_once(client, auth, db):
  app = _bridge(db, "rule-all")
  listed = client.get("/api/connector-confirmations/rules", headers=auth).json()
  [entry] = [a for a in listed["apps"] if a["id"] == app.id]
  every = [{"service": s["service"], "tool": t["tool"]} for s in entry["services"] for t in s["tools"]]

  on = client.put("/api/connector-confirmations/rules", json={"app_id": app.id, "rules": every, "enabled": True}, headers=auth)
  assert on.status_code == 200, on.text
  [entry] = [a for a in on.json()["apps"] if a["id"] == app.id]
  assert all(t["enabled"] for s in entry["services"] for t in s["tools"])

  off = client.put("/api/connector-confirmations/rules", json={"app_id": app.id, "rules": every, "enabled": False}, headers=auth)
  assert off.status_code == 200, off.text
  assert db.query(models.ConnectionAutoApproval).count() == 0


@pytest.mark.parametrize("change", [
  {"service": "google/drive", "tool": "reply"},      # a connection the app may not use
  {"service": "google/gmail", "tool": "trash_message"},  # a tool Google never holds
])
def test_a_rule_outside_the_apps_held_tools_is_refused(client, auth, db, change):
  app = _app(db, f"rule-bad-{change['service'][-5:]}", _contract("google/gmail"))
  body = {"app_id": app.id, "enabled": True, "rules": [{"service": "google/gmail", "tool": "send_message"}, change]}
  assert client.put("/api/connector-confirmations/rules", json=body, headers=auth).status_code == 400
  assert db.query(models.ConnectionAutoApproval).count() == 0


def test_an_agent_cannot_set_a_rule(client, auth, db, chat):
  app = _bridge(db, "rule-agent")
  agent = auth_mod.create_agent_token(chat.id, "test", 0)
  body = {"app_id": app.id, "rules": [{"service": "google/gmail", "tool": "send_message"}], "enabled": True}

  refused = client.put(
    "/api/connector-confirmations/rules", json=body,
    headers={"Authorization": f"Bearer {agent}"},
  )

  assert refused.status_code == 403
  assert db.query(models.ConnectionAutoApproval).count() == 0


def test_the_app_itself_cannot_set_a_rule(client, auth, db):
  app = _bridge(db, "rule-self")
  token = client.post("/api/auth/app-token", json={"app_id": app.id}, headers=auth).json()["token"]
  body = {"app_id": app.id, "rules": [{"service": "google/gmail", "tool": "send_message"}], "enabled": True}

  refused = client.put(
    "/api/connector-confirmations/rules", json=body,
    headers={"Authorization": f"Bearer {token}"},
  )

  assert refused.status_code == 403
  assert db.query(models.ConnectionAutoApproval).count() == 0


def test_the_rules_card_is_saved_already_answered_without_notifying(
  chat, monkeypatch, card_sink, pushes,
):
  """Through the real sink: one write saves the card with its answer, and the
  owner gets no "needs your answer" notification or push for it."""
  import asyncio

  from app import chat_event_sink
  from app.database import SessionLocal
  from tests.test_owner_input_notification import _card_notifications

  monkeypatch.setattr(chat_event_sink, "get_active_sink", lambda chat_id: card_sink)
  question = {"header": "Gmail needs your OK", "question": "**Send it?**", "options": [{"label": "Allow once"}]}

  async def record():
    await confirmations._record_answered(chat.id, question, "Allow once")
    await asyncio.gather(*list(card_sink._side_tasks))

  asyncio.run(record())

  from app import transcript_rows

  with SessionLocal() as fresh:
    saved = fresh.get(models.Chat, chat.id)
    messages = [saved.live_assistant or {}] + [m for _seq, m in transcript_rows.reverse_iter(fresh, saved)]
    (card,) = [b for m in messages for b in m.get("blocks") or [] if b.get("type") == "question"]
    assert saved.pending_question_id is None
  assert confirmations.owner_only_card(card)
  assert card["answers"] == {"**Send it?**": "Allow once"}
  assert _card_notifications(chat.id) == [] and pushes == []
