"""The owner grant: the owner's confirmation, minted only by the owner's own session and spent once."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import auth as auth_mod, contribution_records, models, owner_grants
from tests.test_contribution_direct_merge import MOVED, NAME, NUMBER, SHA, desk  # noqa: F401  (fixture and constants)

MERGE = {"repo": NAME, "number": NUMBER, "head_sha": SHA}
POST = {"repo": NAME, "number": NUMBER, "result_id": "r-" + "1" * 12, "digest": "a" * 64}


def confirm(desk, action, body, **scope):
  """The shell's two calls with the owner's own bearer: preview the sheet, then mint on the owner's tap."""
  ask = {"app_id": desk.app_id, "action": action, "scope": scope, "body": body}
  sheet = desk.client.post("/api/owner-grants/preview", json=ask, headers=desk.owner)
  assert sheet.status_code == 200, sheet.text
  return desk.client.post("/api/owner-grants", json={**ask, "digest": sheet.json()["digest"]}, headers=desk.owner)


def test_the_owner_confirms_once_and_the_posting_agent_spends_it_exactly_once(desk, db):
  owner = db.query(models.Owner).first()
  db.query(models.Chat).filter_by(id="desk-chat").update({"created_by_app_id": desk.app_id})
  db.commit()
  minted = confirm(desk, "respond_post", {**POST, "chat_id": "desk-chat"})
  assert minted.status_code == 200, minted.text
  assert minted.json()["granted"] is True and "id" not in minted.json()  # an app never holds a grant id
  agent = {"Authorization": "Bearer " + auth_mod.create_agent_token(
    "desk-chat", owner.username, owner.token_epoch, run_id="desk-run")}
  spend = lambda: desk.client.post("/api/owner-grants/consume", headers=agent,
                                   json={"app_id": desk.app_id, "action": "respond_post", "body": POST})
  assert spend().status_code == 200
  again = spend()
  assert again.status_code == 403 and again.json()["detail"]["code"] == "owner_grant_required"


DELIVER = "/api/owner-grants/respond-deliver"
RESPOND = {**POST, "chat_id": "desk-chat"}


@pytest.fixture
def respond(desk, db, monkeypatch):
  """Contribute, installed from its manifest, with a PR whose source chat is desk-chat."""
  from fastapi.responses import JSONResponse
  from app.routes import chats_stream
  owner = db.query(models.Owner).first()
  app = db.get(models.App, desk.app_id)
  app.manifest_url = "https://raw.githubusercontent.com/mobius-os/app-contribute/main#manifest-id=contribute"
  db.commit()
  path, _ = contribution_records.record_paths(app.id, "source-pr")
  path.parent.mkdir(parents=True, exist_ok=True)
  contribution_records.write_record(path, {
    "id": "source-pr", "type": "pr", "status": "open", "repo": NAME,
    "number": NUMBER, "url": f"https://github.com/{NAME}/pull/{NUMBER}",
    "chat_id": "desk-chat", "chat_ids": ["desk-chat"],
    "plan": {"action": "pr_update"},
  })
  sent, status = [], {"value": "sent"}
  async def send(body, chat_id, principal, _db):
    sent.append(SimpleNamespace(body=body, chat_id=chat_id, principal=principal))
    return JSONResponse(status_code=202, content={"status": status["value"]})
  monkeypatch.setattr(chats_stream, "send_message", send)
  header = {"Authorization": "Bearer " + auth_mod.create_app_token(
    app.id, owner.username, owner.token_epoch, app_nonce=app.token_nonce,
  )}
  agent = {"Authorization": "Bearer " + auth_mod.create_agent_token(
    "desk-chat", owner.username, owner.token_epoch, run_id="desk-run",
  )}
  return SimpleNamespace(
    app=app, record_path=path, sent=sent, status=status,
    deliver=lambda body=RESPOND: desk.client.post(DELIVER, json=body, headers=header),
    spend=lambda: desk.client.post("/api/owner-grants/consume", headers=agent,
                                   json={"app_id": app.id, "action": "respond_post", "body": POST}),
  )


def test_respond_delivery_needs_the_owners_live_grant(desk, respond):
  assert respond.deliver().status_code == 403
  assert respond.sent == []


def test_respond_delivery_wakes_the_source_chat_with_the_apps_own_helper(desk, respond):
  assert confirm(desk, "respond_post", RESPOND).status_code == 200
  reply = respond.deliver()
  assert reply.status_code == 200, reply.text
  [wake] = respond.sent
  assert wake.chat_id == "desk-chat" and wake.principal.app_id is None
  assert wake.body.hidden is True
  helper = str(Path(respond.app.source_dir) / "respond_result.py")
  assert f"python3 {helper} post --pr {NAME}#{NUMBER} --id r-111111111111" in wake.body.content


def test_respond_delivery_is_idempotent_per_grant(desk, respond):
  assert confirm(desk, "respond_post", RESPOND).status_code == 200
  assert respond.deliver().status_code == 200
  assert respond.deliver().status_code == 200
  # One grant, one message id: the chat drops the repeat.
  assert respond.sent[0].body.cid == respond.sent[1].body.cid
  assert respond.spend().status_code == 200
  assert confirm(desk, "respond_post", RESPOND).status_code == 200
  assert respond.deliver().status_code == 200
  assert respond.sent[-1].body.cid != respond.sent[0].body.cid


def test_a_rejected_respond_wake_is_not_reported_delivered(desk, respond):
  assert confirm(desk, "respond_post", RESPOND).status_code == 200
  respond.status["value"] = "rejected"
  assert respond.deliver().status_code == 409


def test_a_live_grant_does_not_bypass_the_source_chat_link(desk, respond):
  assert confirm(desk, "respond_post", RESPOND).status_code == 200
  linked = contribution_records.read_record(respond.record_path)
  linked.update(chat_id="somewhere-else", chat_ids=[])
  contribution_records.write_record(respond.record_path, linked)
  assert respond.deliver().status_code == 404
  assert respond.deliver({**RESPOND, "chat_id": "unrelated-chat"}).status_code in (403, 404)
  assert respond.sent == []


def test_respond_delivery_names_contribute_by_its_manifest_not_its_slug(desk, db, respond):
  assert confirm(desk, "respond_post", RESPOND).status_code == 200
  respond.app.slug, respond.app.source_dir = "contribute-2", "/data/apps/contribute-2"
  db.commit()
  assert respond.deliver().status_code == 200
  assert "python3 /data/apps/contribute-2/respond_result.py post" in respond.sent[-1].body.content
  respond.app.slug, respond.app.manifest_url = "contribute", None
  db.commit()
  assert respond.deliver().status_code == 403
  assert len(respond.sent) == 1


def test_a_foreign_package_declaring_contributes_id_is_refused(desk, db, respond):
  """Any manifest can declare the id; only Contribute's own repository is Contribute."""
  assert confirm(desk, "respond_post", RESPOND).status_code == 200
  respond.app.manifest_url = "https://raw.githubusercontent.com/someone/app-contribute/main#manifest-id=contribute"
  db.commit()
  assert respond.deliver().status_code == 403
  assert respond.sent == []


def test_an_app_an_agent_and_a_helper_can_neither_preview_nor_mint(desk, db):
  owner = db.query(models.Owner).first()
  app_tokens = [auth_mod.create_app_token(app.id, owner.username, owner.token_epoch, app_nonce=app.token_nonce)
                for app in db.query(models.App).filter(models.App.slug.in_(["contribute", "other"]))]
  agent = auth_mod.create_agent_token("desk-chat", owner.username, owner.token_epoch, run_id="desk-run")
  helper = auth_mod.create_agent_token("desk-chat", owner.username, owner.token_epoch,
                                       delegation_id="child", delegation_chat="desk-chat")
  # An agent can mint an app token for Contribute, but not a clean one: it carries the agent's chat.
  minted = desk.client.post("/api/auth/app-token", json={"app_id": desk.app_id},
                            headers={"Authorization": f"Bearer {agent}"}).json()["token"]
  ask = {"app_id": desk.app_id, "action": "merge", "scope": {}, "body": MERGE}
  for token in [*app_tokens, agent, helper, minted]:
    headers = {"Authorization": f"Bearer {token}"}
    assert desk.client.post("/api/owner-grants/preview", json=ask, headers=headers).status_code == 403
    assert desk.client.post("/api/owner-grants", json={**ask, "digest": "0" * 64}, headers=headers).status_code == 403
  assert db.query(models.OwnerGrant).count() == 0
  laundered = {"Authorization": f"Bearer {minted}"}
  merge = desk.client.post(f"/api/github/contributions/{desk.app_id}/pulls/merge", json=MERGE, headers=laundered)
  assert merge.status_code == 403  # the owner-tap route refuses it ...
  assert desk.client.get(f"/api/github/contributions/{desk.app_id}/review-presets",
                         headers=laundered).status_code == 200  # ... and only that route
  assert desk.github.calls == []


def test_every_app_token_merges_only_with_a_grant_for_that_exact_request_whatever_it_declares(desk, db):
  """The per-app opt-in ended: an app that never declared owner_confirm is refused without the owner's tap."""
  refused = desk.post("contribute", tapped=False)
  assert refused.status_code == 403 and refused.json()["detail"] == owner_grants.OWNER_GRANT_REQUIRED
  assert confirm(desk, "merge", MERGE).status_code == 200
  assert desk.post("contribute", {**MERGE, "head_sha": MOVED}, tapped=False).status_code == 403  # another head
  assert desk.post("contribute", tapped=False).status_code == 200  # the grant for the head the owner saw
  desk.github.pull.update(merged=False, state="open")
  assert desk.post("contribute", tapped=False).status_code == 403  # and one request spends it
  assert [merge["sha"] for merge in desk.github.merges] == [SHA]


def test_an_app_token_an_agent_minted_cannot_spend_the_owners_grant(desk, db):
  owner = db.query(models.Owner).first()
  agent = auth_mod.create_agent_token("desk-chat", owner.username, owner.token_epoch, run_id="desk-run")
  minted = desk.client.post("/api/auth/app-token", json={"app_id": desk.app_id},
                            headers={"Authorization": f"Bearer {agent}"}).json()["token"]
  assert confirm(desk, "merge", MERGE).status_code == 200
  laundered = desk.client.post(f"/api/github/contributions/{desk.app_id}/pulls/merge", json=MERGE,
                               headers={"Authorization": f"Bearer {minted}"})
  assert laundered.status_code == 403
  assert desk.github.merges == []
  assert desk.post("contribute", tapped=False).status_code == 200  # the grant was left for the app's own token


def test_every_status_change_the_owner_taps_has_an_action_a_grant_can_cover():
  """A route that spends a grant for an action nobody can confirm is refused for good, so the two lists agree."""
  from app import contribution_pull_status as pull_status
  from app.routes import contribution_owner_grants as grants
  assert {change.machine_action for change in pull_status.CHANGES.values()} <= set(grants.GUARDED)
