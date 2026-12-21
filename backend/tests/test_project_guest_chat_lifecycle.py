"""A project member who joined by @handle has an owner's controls over their
own chat: they condense it, move it to another provider and read its usage,
through its embedded session (``chat:lifecycle``, ``routes/chat_embed``).
Their own subscription pays for it, so nothing here consults the host's
sign-in or changes the host owner's defaults. Nobody else's session gains
these controls."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app import compaction, models, providers, transcript_rows
from app.config import get_settings
from app.routes.project_handle_invites import _seal


def _member(client, auth, db, *, handle: str | None = "sam", project=None, name="Sam"):
  if project is None:
    project = client.post(
      "/api/projects", headers=auth, json={"name": "Shared", "template_id": "blank"},
    ).json()["id"]
  invite = client.post(
    f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": "Sam"},
  ).json()
  body = client.post("/api/projects/invites/redeem", json={
    "invite": urlsplit(invite["join_url"]).fragment, "display_name": name,
  }).json()
  if handle:
    member = db.get(models.ProjectMember, body["member_id"])
    member.handle = handle
    member.relay_url = "https://guest.example"
    member.relay_secret_sealed = _seal("s" * 40)
    db.commit()
  return project, {"Authorization": f"Bearer {body['access_token']}"}


def _start(client, project, headers):
  response = client.post(f"/api/projects/{project}/guest-chats", headers=headers)
  assert response.status_code == 201, response.text
  return response.json()["id"]


def _open(client, project, chat_id, headers, instance="guest-instance-0001"):
  minted = client.post(
    f"/api/projects/{project}/guest-chats/{chat_id}/embed-capability",
    headers=headers, json={"instance_id": instance},
  )
  assert minted.status_code == 200, minted.text
  exchanged = client.post(
    "/api/app-chat-embeds/session", json={"instance_id": instance},
    headers={"Authorization": f"Bearer {minted.json()['capability']}"},
  )
  assert exchanged.status_code == 200, exchanged.text
  session = exchanged.json()
  return session, {"Authorization": f"Bearer {session['token']}", "X-Mobius-Embed-Instance": instance}


def _converse(db, chat_id, provider="claude"):
  chat = db.get(models.Chat, chat_id)
  transcript_rows.replace_all(db, chat, [
    {"role": "user", "content": "Plan the garden"},
    {"role": "assistant", "content": "Beds by the fence."},
  ])
  chat.provider = provider
  chat.has_messages = True
  db.commit()
  note = Path(get_settings().data_dir) / "shared" / "memory" / "chats" / chat_id / "index.md"
  note.parent.mkdir(parents=True, exist_ok=True)
  note.write_text(
    "---\ntype: chat\n---\n## Summary\nshort\n\n## Digest\nBeds by the fence.\n\n## Facts & intent\n- x\n",
    encoding="utf-8",
  )


def _switch(provider="codex"):
  return {
    "switch_id": "switch-1", "provider": provider,
    "agent_settings_json": {"model": "gpt-5.4", "effort": "high", "effort_by_provider": {"codex": "high"}},
  }


@pytest.fixture
def host_signed_out(monkeypatch):
  """This Möbius is signed in to nothing: a chat the guest pays for must not need it."""
  for name in ("ClaudeProvider", "CodexProvider"):
    monkeypatch.setattr(getattr(providers, name), "check_auth", lambda self, _d: "Not signed in here.")


def test_a_guest_who_pays_their_own_way_switches_their_own_chats_provider(client, auth, db, host_signed_out):
  project, sam = _member(client, auth, db)
  chat_id = _start(client, project, sam)
  session, headers = _open(client, project, chat_id, sam)
  assert {"chat:lifecycle", "chat:usage"} <= set(session["operations"])
  _converse(db, chat_id)
  owner_before = (db.query(models.Owner).first().provider, providers._load_agent_settings(get_settings().data_dir))

  detail = client.get(f"/api/chats/{chat_id}", headers=headers).json()
  assert detail["provider_switch_locked"] is False
  switched = client.post(f"/api/chats/{chat_id}/provider-switch", headers=headers, json=_switch())
  assert switched.status_code == 200, switched.text
  db.expire_all()
  assert db.get(models.Chat, chat_id).provider == "codex"
  # The guest's pick is theirs: the host owner's new-chat defaults stay put.
  assert (db.query(models.Owner).first().provider, providers._load_agent_settings(get_settings().data_dir)) == owner_before
  # Their own chat's usage is their own spend.
  assert client.get(f"/api/chats/{chat_id}/usage", headers=headers).status_code == 200


def test_a_guest_who_pays_their_own_way_condenses_their_chat_through_their_own_mobius(client, auth, db, monkeypatch, host_signed_out):
  project, sam = _member(client, auth, db)
  chat_id = _start(client, project, sam)
  _session, headers = _open(client, project, chat_id, sam)
  _converse(db, chat_id)
  asked = []

  async def summarize(material, **kwargs):
    asked.append(kwargs["chat_id"])
    await kwargs["checkpoint"](1, "## Summary\nBeds by the fence.\n")
    return {"complete": True, "briefing": "## Summary\nBeds by the fence.\n"}

  monkeypatch.setattr(compaction, "summarize_batch", summarize)
  condensed = client.post(f"/api/chats/{chat_id}/compact", headers=headers, json={"batch_id": "batch-1"})
  assert condensed.status_code == 200, condensed.text
  assert condensed.json()["ok"] is True
  # The summary names the chat, so it is asked through the guest's relay
  # (compaction._summary_access), never with this Möbius's login.
  assert asked == [chat_id]
  assert client.get(f"/api/chats/{chat_id}/compact-progress", headers=headers).status_code == 200
  assert client.post(f"/api/chats/{chat_id}/compact-stop", headers=headers).status_code == 200


def test_the_lifecycle_session_reaches_only_its_own_chat(client, auth, db):
  project, sam = _member(client, auth, db)
  chat_id = _start(client, project, sam)
  _session, headers = _open(client, project, chat_id, sam)
  db.get(models.Chat, chat_id).has_messages = True
  db.commit()
  other = _start(client, project, sam)
  owners = client.post("/api/chats", headers=auth, json={}).json()["id"]
  for target in (other, owners):
    assert client.post(f"/api/chats/{target}/compact", headers=headers, json={}).status_code == 403
    assert client.post(f"/api/chats/{target}/provider-switch", headers=headers, json=_switch()).status_code == 403
    assert client.get(f"/api/chats/{target}/compact-progress", headers=headers).status_code == 403


def test_a_link_guest_picks_any_owner_model_but_never_sees_her_spend(client, auth, db):
  project, link = _member(client, auth, db, handle=None)
  link_chat = _start(client, project, link)
  session, headers = _open(client, project, link_chat, link)
  # The host's subscription carries a link guest's chat. The owner lets them
  # use any of her models, so it switches like any chat; its usage stays hers.
  assert "chat:lifecycle" in session["operations"]
  assert "chat:usage" not in session["operations"]
  assert client.get(f"/api/chats/{link_chat}", headers=headers).json()["provider_switch_locked"] is False


def test_a_reader_never_condenses_or_switches(client, auth, db):
  project, link = _member(client, auth, db, handle=None)

  # Someone else's shared chat, even one its author pays for, only reads.
  # (Two people in one project can't share a name.)
  _project, sam = _member(client, auth, db, project=project, name="Sam B")
  shared = _start(client, project, sam)
  assert client.patch(f"/api/projects/{project}/guest-chats/{shared}", headers=sam, json={"shared": True}).status_code == 200
  reader, reader_headers = _open(client, project, shared, link, instance="reader-instance-0001")
  assert reader["role"] == "reader" and "chat:lifecycle" not in reader["operations"]
  assert client.post(f"/api/chats/{shared}/compact", headers=reader_headers, json={}).status_code == 403


def test_to_the_owner_a_paying_guests_chat_still_does_not_exist(client, auth, db):
  project, sam = _member(client, auth, db)
  chat_id = _start(client, project, sam)
  db.get(models.Chat, chat_id).has_messages = True
  db.commit()
  assert client.post(f"/api/chats/{chat_id}/compact", headers=auth, json={}).status_code == 404
  assert client.post(f"/api/chats/{chat_id}/provider-switch", headers=auth, json=_switch()).status_code == 404
