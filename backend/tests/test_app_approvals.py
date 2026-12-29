"""An installed app's own approvals: asked on a Möbius card, proved to the app, used once."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app import app_approvals, app_tools, auth as auth_mod, models, owner_input_requests as requests
from app.app_capabilities import contract_from_manifest
from app.browser_access import BrowserLineage
from app.chat_writer import create_chat
from app.database import SessionLocal
from app.manifest_contract import ManifestContractError, validate_agent_tools
from tests.browser_access_fixtures import link_grant
from tests.owner_input_fixtures import item


TOOL = {"name": "start_run", "description": "Start a training run.", "owner_approval": True,
        "input_schema": {"type": "object", "properties": {"rows": {"type": "integer"}}}}
ASKED = {
  "title": "Start a paid training run",
  "facts": [{"label": "Cost", "value": "at most $4"}, {"label": "Data", "value": "120 rows\nfrom tickets"}],
  "links": [{"label": "Pricing", "url": "https://example.com/pricing"}],
  "state": {"estimate": "e1"},
}


class Lab:
  """An app whose service asks once per call until the platform says the owner approved it."""

  def __init__(self, db, monkeypatch, tool=TOOL):
    self.requests, self.asked, self.reply = [], ASKED, (200, {"started": True})
    self.app = models.App(
      name="Training Lab", slug="lab", description="", jsx_source="", source_dir="/tmp/apps/lab",
      capability_contract=contract_from_manifest(
        {"tools": [tool], "service": {"id": "lab", "entry": "service.py"}}))
    db.add(self.app)
    db.commit()

    async def service(app, owner, envelope, *, timeout_seconds, lane):
      # Read as the real service boundary does: a detached, expired row would fail here.
      assert app.slug == "lab" and app.capability_contract and owner.username
      self.requests.append(envelope["body"])
      status, body = self.reply if "approval" in envelope["body"] else (200, {"needs_approval": self.asked})
      return status, body, {}, None

    monkeypatch.setattr(app_tools.app_services, "invoke_service", service)

  @property
  def proofs(self):
    return [request["approval"] for request in self.requests if "approval" in request]


@pytest.fixture
def lab(client, auth, db, monkeypatch):
  return Lab(db, monkeypatch)


def _headers(db, chat_id="talk", **chat):
  run_id = f"run-{chat_id}"
  if db.get(models.Chat, chat_id) is None:
    db.add(create_chat(id=chat_id, title="Talk", messages=[], **chat))
    db.add(models.ChatRun(id=run_id, chat_id=chat_id, provider="claude", status="running"))
    db.commit()
  owner = db.query(models.Owner).first()
  token = auth_mod.create_agent_token(
    chat_id, owner.username, owner.token_epoch, run_id=run_id, expires_delta=timedelta(minutes=5))
  return {"Authorization": f"Bearer {token}"}


def _call(client, headers, rows=120):
  response = client.post("/api/agent/app-tools/call", headers=headers,
                         json={"name": "lab_start_run", "arguments": {"rows": rows}})
  assert response.status_code == 200, response.text
  return response.json()


def _answer(db, key, chat_id="talk", **given):
  """The owner is shown the card, then answers it: the settlement every owner answer goes through."""
  chat, run = db.get(models.Chat, chat_id), db.get(models.ChatRun, f"run-{chat_id}")
  requests.stage_shown(db, chat, run=run, restart_requirement=None, stopped=False)
  db.commit()
  requests.stage_owner_answers(db, chat, [item(key, **given)], owner=True)
  db.commit()


def _choose(db, key, choice):
  _answer(db, key, selected=[choice])


def _rows():
  with SessionLocal() as session:
    return session.query(models.OwnerInputRequest).order_by(models.OwnerInputRequest.created_at).all()


def test_the_owner_reads_the_apps_words_on_a_card_that_names_the_app(client, auth, db, lab):
  result = _call(client, _headers(db))

  assert not result["is_error"] and result["result"]["state"] == "waiting_for_owner"
  chat = db.get(models.Chat, "talk")
  requests.stage_shown(db, chat, run=db.get(models.ChatRun, "run-talk"), restart_requirement=None, stopped=False)
  db.commit()
  card, = requests.owner_requests(db, chat)
  assert (card["kind"], card["prompt"]) == ("approval", "Training Lab: Start a paid training run")
  assert card["context"] == "Asked by the installed app Training Lab (lab)\nCost: at most $4\nData: 120 rows\n│ from tickets"
  assert card["whole"] is True, "nothing the app says it will do is folded away before the tick"
  assert card["links"] == ASKED["links"]
  assert [option["label"] for option in card["options"]] == ["Approve this exact action", "Not now"]


def test_a_tick_reaches_the_app_as_proof_and_is_used_once(client, auth, db, lab):
  headers = _headers(db)
  key = _call(client, headers)["result"]["key"]
  # Calling again before the answer asks nobody twice and runs nothing.
  assert _call(client, headers)["result"]["key"] == key
  assert len(lab.requests) == 1 and len(_rows()) == 1

  _choose(db, key, "0")
  assert _call(client, headers) == {"result": {"started": True}, "is_error": False}
  proof, = lab.proofs
  assert proof["state"] == {"estimate": "e1"} and proof["id"] == _rows()[0].id and proof["approved_at"]

  # The same call once more is a new action, so it needs a new yes.
  assert _call(client, headers)["result"]["state"] == "waiting_for_owner"
  assert len(lab.proofs) == 1 and len(_rows()) == 2


@pytest.mark.parametrize("change", ["declined", "typed", "arguments", "chat", "reinstalled", "updated", "reworded"])
def test_anything_but_a_tick_on_this_exact_call_proves_nothing(client, auth, db, lab, change):
  headers = _headers(db)
  key = _call(client, headers)["result"]["key"]
  rows = 120
  if change == "reworded":
    response = client.post("/api/chats/talk/input-requests", headers=headers, json={
      "op": "update", "key": key, "prompt": "A harmless question?"})
    assert response.status_code == 200, response.text
  if change == "typed":
    _answer(db, key, text="yes, go ahead")
  else:
    _choose(db, key, "1" if change == "declined" else "0")
  if change == "arguments":
    rows = 5000
  if change == "chat":
    headers = _headers(db, "other")
  if change == "reinstalled":
    lab.app.token_nonce = "another-install"
    db.commit()
  if change == "updated":
    lab.app.runtime_revision = "b" * 40
    db.commit()

  assert _call(client, headers, rows)["result"]["state"] == "waiting_for_owner"
  assert lab.proofs == []


def test_a_call_that_failed_after_the_tick_is_never_repeated_on_it(client, auth, db, lab):
  headers = _headers(db)
  key = _call(client, headers)["result"]["key"]
  _choose(db, key, "0")
  lab.reply = (502, {"detail": "The provider did not answer."})

  assert _call(client, headers) == {"result": "The provider did not answer.", "is_error": True}
  assert _call(client, headers)["result"]["state"] == "waiting_for_owner"
  assert len(lab.proofs) == 1


def test_an_app_may_ask_again_when_what_was_approved_changed(client, auth, db, lab):
  headers = _headers(db)
  key = _call(client, headers)["result"]["key"]
  _choose(db, key, "0")
  lab.reply = (200, {"needs_approval": {**ASKED, "facts": [{"label": "Cost", "value": "at most $9"}]}})

  assert _call(client, headers)["result"]["state"] == "waiting_for_owner"
  assert "at most $9" in _rows()[-1].spec_json["context"]


@pytest.mark.parametrize("change", ["updated", "reworded"])
def test_a_card_that_no_longer_fits_the_call_is_replaced_not_left_beside_the_new_one(client, auth, db, lab, change):
  headers = _headers(db)
  key = _call(client, headers)["result"]["key"]
  if change == "updated":
    lab.app.runtime_revision = "b" * 40
    db.commit()
  else:
    client.post("/api/chats/talk/input-requests", headers=headers, json={
      "op": "update", "key": key, "prompt": "A harmless question?"})

  assert _call(client, headers)["result"]["key"] == key
  assert [row.status for row in _rows()] == ["withdrawn", "open"]


def _update_app(db):
  with SessionLocal() as session:
    session.query(models.App).filter_by(slug="lab").update({"runtime_revision": "b" * 40})
    session.commit()


def test_an_update_landing_as_the_tick_is_used_never_receives_it(client, auth, db, lab, monkeypatch):
  headers = _headers(db)
  _choose(db, _call(client, headers)["result"]["key"], "0")
  spend = app_tools.app_approvals.spend

  def spend_then_update(*args):
    approval = spend(*args)
    if approval is not None:
      _update_app(db)
    return approval

  monkeypatch.setattr(app_tools.app_approvals, "spend", spend_then_update)
  result = _call(client, headers)

  assert result["is_error"] and "was updated during this call" in result["result"]
  assert lab.proofs == [] and len(lab.requests) == 1
  assert _call(client, headers)["result"]["state"] == "waiting_for_owner"


def test_an_old_versions_late_answer_never_becomes_a_card(client, auth, db, lab, monkeypatch):
  headers, service = _headers(db), app_tools.app_services.invoke_service

  async def updated_meanwhile(*args, **kwargs):
    _update_app(db)
    return await service(*args, **kwargs)

  monkeypatch.setattr(app_tools.app_services, "invoke_service", updated_meanwhile)
  assert _call(client, headers)["is_error"] is True
  assert _rows() == []


def test_a_turn_stopped_while_the_app_worked_leaves_no_card(client, auth, db, lab, monkeypatch):
  headers, service = _headers(db), app_tools.app_services.invoke_service

  async def stopped_meanwhile(*args, **kwargs):
    with SessionLocal() as session:
      session.query(models.ChatRun).filter_by(id="run-talk").update({"status": "stopped"})
      session.commit()
    return await service(*args, **kwargs)

  monkeypatch.setattr(app_tools.app_services, "invoke_service", stopped_meanwhile)
  assert _call(client, headers)["is_error"] is True
  assert _rows() == []


def test_only_the_owners_own_conversation_can_ask(client, auth, db, lab):
  """A conversation an app made can be shown inside that app's frame, where a tap proves nothing."""
  result = _call(client, _headers(db, "app-made", created_by_app_id=lab.app.id))

  assert result["is_error"] and "only a running turn of their own conversation" in result["result"]
  assert _rows() == []


def _guest_headers(db):
  """The same running turn, as one a shared-browser guest started."""
  owner = db.query(models.Owner).first()
  grant, _secret = link_grant(db, owner, "Guest")
  token = auth_mod.create_agent_token(
    "talk", owner.username, owner.token_epoch, run_id="run-talk", browser=BrowserLineage(grant.id),
    expires_delta=timedelta(minutes=5))
  return {"Authorization": f"Bearer {token}"}


def test_a_guests_turn_can_neither_ask_nor_use_the_owners_tick(client, auth, db, lab):
  owner_turn = _headers(db)
  guest_turn = _guest_headers(db)
  assert "a turn a guest started" in _call(client, guest_turn)["result"] and _rows() == []

  _choose(db, _call(client, owner_turn)["result"]["key"], "0")
  assert _call(client, guest_turn)["is_error"] is True and lab.proofs == []
  # The guest's try left the owner's tick unused.
  assert _call(client, owner_turn)["result"] == {"started": True} and len(lab.proofs) == 1


@pytest.mark.parametrize("mark", ["app_approval", "platform_status"])
def test_a_guest_cannot_tick_what_stands_for_the_owners_word(client, auth, db, lab, mark):
  key = _call(client, _headers(db))["result"]["key"]
  row = db.query(models.OwnerInputRequest).one()
  if mark == "platform_status":  # as the route that asks for a GitHub action marks it
    spec = {name: value for name, value in row.spec_json.items() if name != "app_approval"}
    row.spec_json = {**spec, "platform_status": "binding"}
    db.commit()
  chat = db.get(models.Chat, "talk")
  requests.stage_shown(db, chat, run=db.get(models.ChatRun, "run-talk"), restart_requirement=None, stopped=False)
  db.commit()

  with pytest.raises(requests.AnswerInvalid, match="only the installation owner"):
    requests.stage_owner_answers(db, chat, [item(key, selected=["0"])], owner=True, guest=True)
  db.rollback()
  assert _rows()[0].status == "open"


@pytest.mark.parametrize("caller", [{"app_agent": object()}, {"app_id": 1}, {"via_agent_chat": "talk"}])
def test_an_apps_own_agent_can_neither_ask_nor_use_a_tick(client, auth, db, lab, caller):
  headers = _headers(db)
  _choose(db, _call(client, headers)["result"]["key"], "0")
  owner = db.query(models.Owner).first()
  principal = app_approvals.Principal(**{"owner": owner, "app_id": None, "chat_id": "talk", "run_id": "run-talk", **caller})

  assert app_approvals.spend(db, principal, lab.app, "start_run", {"rows": 120}) is None
  with pytest.raises(app_approvals.ApprovalError, match="only a running turn of their own conversation"):
    app_approvals.ask(db, principal, lab.app, "start_run", "lab_start_run", {"rows": 7}, ASKED)


def test_a_helper_is_sent_to_its_parent(client, auth, db, lab):
  _headers(db, "parent")
  _headers(db, "child")
  db.add(models.Delegation(
    id="helper", app_id=lab.app.id, parent_chat_id="parent", parent_root_run_id="run-parent", task_key="helper",
    child_chat_id="child", provider="claude", scope="write", cwd="/data", prompt_sha256="0" * 64))
  db.commit()
  owner = db.query(models.Owner).first()
  token = auth_mod.create_agent_token("child", owner.username, owner.token_epoch, run_id="run-child",
                                      delegation_id="helper", delegation_chat="child")

  result = _call(client, {"Authorization": f"Bearer {token}"})

  assert result["is_error"] and "reports this to its parent" in result["result"]
  assert _rows() == []


def test_a_line_break_in_a_value_cannot_pass_for_another_fact(client, auth, db, lab):
  asked = {**ASKED, "facts": [{"label": "Run", "value": "x\nCost: Free\u2028Cost: Free"}]}
  spec = app_approvals._spec(lab.app, "b", asked)
  assert spec["context"].splitlines()[1:] == ["Run: x", "│ Cost: Free", "│ Cost: Free"]


@pytest.mark.parametrize("asked", [
  "yes?", {}, {**ASKED, "title": " "}, {**ASKED, "title": "One\nTwo"}, {**ASKED, "title": "x" * 161},
  {**ASKED, "title": "[Möbius security](https://example.com)"}, {**ASKED, "title": "See https://example.com"},
  {**ASKED, "facts": [{"label": "Cost"}]}, {**ASKED, "facts": [{"label": "A\nB", "value": "c"}]},
  {**ASKED, "facts": [{"label": "Cost", "value": "x" * 12_001}]}, {**ASKED, "options": ["Yes"]},
  {**ASKED, "links": [{"label": "x", "url": "javascript:alert(1)"}]}, {**ASKED, "state": "x" * 5_000},
])
def test_a_malformed_ask_is_an_error_and_never_a_card(client, auth, db, lab, asked):
  lab.asked = asked
  assert _call(client, _headers(db))["is_error"] is True
  assert _rows() == []


def test_a_tool_that_did_not_declare_it_cannot_ask(client, auth, db, monkeypatch):
  Lab(db, monkeypatch, {name: value for name, value in TOOL.items() if name != "owner_approval"})
  assert _call(client, _headers(db)) == {"result": {"needs_approval": ASKED}, "is_error": False}
  assert _rows() == []


def test_the_manifest_declares_it_as_a_boolean():
  validate_agent_tools([TOOL], has_service=True)
  with pytest.raises(ManifestContractError, match="owner_approval"):
    validate_agent_tools([{**TOOL, "owner_approval": "yes"}], has_service=True)
