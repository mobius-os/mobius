"""One person invited by @handle has one place in a project, and leaving it,
or being removed from it, really ends it on both sides.

Both Möbius instances are this one test server: every outbound peer request is
looped back into the app, with the headers it was sent with.
"""
from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from urllib.parse import urlsplit

import httpx
import pytest

from app import agent_relay, models, remote_project_access
from app.config import get_settings
from app.database import SessionLocal
from app.routes import project_agent_relay, project_member_access, remote_projects
from app.routes import project_handle_invites as invites
from app.timeutil import now_naive_utc

HOST = "ana.example"


@pytest.fixture
def peers(client, monkeypatch):
  monkeypatch.setattr(get_settings(), "frontend_origin", f"https://{HOST}")
  # `offline`: path endings the host doesn't answer. `guest`: the handle the
  # guest has now, `bob`: whose Möbius the directory names for it. `spent`:
  # what each redemption sent.
  state = {"me": "ana", "calls": [], "offline": (), "guest": "bob", "bob": HOST, "spent": []}

  async def resolve(_db, _owner_id, handle):
    return [state["bob"] if handle == state["guest"] else HOST]

  async def own_handle(_db, _owner):
    return state["me"]

  async def federation(method, url, *, json=None, content=None, params=None, headers=None, **_):
    parts = urlsplit(url)
    state["calls"].append(parts.path)
    if parts.path.endswith(state["offline"]):
      raise httpx.ConnectError("unreachable")
    if parts.path.endswith("/redeem"):
      state["spent"].append(json)
    if parts.path.endswith("/inbox"):
      state["me"] = state["guest"]
    try:
      return client.request(method, parts.path, params=params, json=json, content=content, headers=headers)
    finally:
      if parts.path.endswith("/inbox"):
        state["me"] = "ana"

  monkeypatch.setattr(invites, "resolve_handle_hosts", resolve)
  monkeypatch.setattr(invites, "owner_handle", own_handle)
  monkeypatch.setattr(project_agent_relay, "validate_url_safe", lambda _url: None)
  for module in (invites, remote_project_access, agent_relay, remote_projects):
    monkeypatch.setattr(module, "federation_request", federation)
  invites.inbox_limiter.reset()
  return state


@pytest.fixture
def project(client, auth):
  return client.post("/api/projects", headers=auth, json={"name": "Garden", "template_id": "blank"}).json()["id"]


def _send(client, auth, peers, project):
  peers["me"] = "ana"
  sent = client.post("/api/project-invites/send", headers=auth, json={"project_id": project, "handle": f"@{peers['guest']}"})
  assert sent.status_code == 200, sent.text
  return sent.json()["id"]


def _received(client, auth):
  return client.get("/api/project-invites", headers=auth).json()


def _accept(client, auth, peers, invite_id=None):
  invite_id = invite_id or next(row["id"] for row in _received(client, auth) if row["status"] == "pending")
  peers["me"] = peers["guest"]
  accepted = client.post(f"/api/project-invites/{invite_id}/accept", headers=auth)
  assert accepted.status_code == 200, accepted.text
  return invite_id


def _join(client, auth, peers, project):
  _send(client, auth, peers, project)
  return _accept(client, auth, peers)


def _leave(client, auth, invite_id):
  """Leave, and wait until the host was told or could not be reached.

  ``client`` closes its event loop with each answer, which would cut off the
  telling that goes on after it; a running server's loop stays open."""
  async def left():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://testserver") as http:
      answer = await http.delete(f"/api/project-invites/{invite_id}", headers=auth)
    await asyncio.gather(*remote_project_access._telling)
    return answer
  return asyncio.run(left())


def _chat(client, auth, invite_id):
  started = client.post(f"/api/remote-projects/{invite_id}/guest-chats", headers=auth, json={})
  assert started.status_code == 201, started.text
  return started.json()["id"]


def _chats(client, auth, invite_id):
  return [row["id"] for row in client.get(f"/api/remote-projects/{invite_id}/guest-chats", headers=auth).json()]


def _people(client, auth, project):
  view = client.get(f"/api/projects/{project}/collaboration", headers=auth).json()
  return [row["display_name"] for row in view["members"][1:]], [row["invitee_name"] for row in view["invites"]]


def _token(db, invite_id):
  db.expire_all()
  return invites._unseal(db.get(models.ReceivedProjectInvite, invite_id).access_token_sealed)


def _opens(client, project, token):
  return client.get(f"/api/projects/{project}", headers={"Authorization": f"Bearer {token}"}).status_code


# -- one place ----------------------------------------------------------------------

def test_a_second_invitation_replaces_the_one_still_waiting_on_both_sides(client, auth, db, peers, project):
  first = _send(client, auth, peers, project)
  second = _send(client, auth, peers, project)
  assert _people(client, auth, project) == ([], ["@bob"])
  assert db.get(models.ProjectInvite, first).revoked_at is not None
  assert db.get(models.ProjectInvite, second).revoked_at is None
  assert len(_received(client, auth)) == 1
  _accept(client, auth, peers)
  assert _people(client, auth, project) == (["@bob"], [])


def test_a_second_invitation_that_never_arrives_leaves_the_first_one_working(client, auth, peers, project):
  _send(client, auth, peers, project)
  peers["offline"] = ("/inbox",)
  peers["me"] = "ana"
  refused = client.post("/api/project-invites/send", headers=auth, json={"project_id": project, "handle": "@bob"})
  assert refused.status_code == 502
  assert _people(client, auth, project) == ([], ["@bob"])
  _accept(client, auth, peers)
  assert _people(client, auth, project) == (["@bob"], [])


def test_another_projects_or_persons_invitation_is_left_alone(client, auth, peers, project):
  other = client.post("/api/projects", headers=auth, json={"name": "Kitchen", "template_id": "blank"}).json()["id"]
  _send(client, auth, peers, project)
  _send(client, auth, peers, other)
  client.post(f"/api/projects/{other}/invites", headers=auth, json={"invitee_name": None})
  _send(client, auth, peers, other)
  assert _people(client, auth, project)[1] == ["@bob"]
  assert sorted(_people(client, auth, other)[1], key=str) == ["@bob", None]
  assert sorted(row["project_name"] for row in _received(client, auth)) == ["Garden", "Kitchen"]


def test_accepting_again_opens_the_place_they_have_with_its_private_chats(client, auth, db, peers, project):
  """Someone whose Möbius lost its access is invited again."""
  first = _join(client, auth, peers, project)
  chat = client.post(f"/api/remote-projects/{first}/guest-chats", headers=auth, json={})
  assert chat.status_code == 201, chat.text
  _send(client, auth, peers, project)
  second = _accept(client, auth, peers)
  assert _people(client, auth, project) == (["@bob"], [])
  assert [row["id"] for row in _received(client, auth)] == [second]
  mine = client.get(f"/api/remote-projects/{second}/guest-chats", headers=auth).json()
  assert [row["id"] for row in mine] == [chat.json()["id"]]
  # Only the first time is news to the owner.
  titles = [row.title for row in db.query(models.Notification) if "joined" in row.title]
  assert titles == ["@bob joined “Garden”"]


@contextlib.contextmanager
def _older_host(monkeypatch, *, answers=True):
  """Ana's Möbius from before this: an accepted invitation only adds a place,
  and its answer does not speak of others. Without ``answers``, that answer
  is lost."""
  peer = invites.federation_request

  async def older(method, url, **request):
    response = await peer(method, url, **request)
    if not url.endswith("/redeem"):
      return response
    if not answers:
      raise httpx.ReadTimeout("lost")
    return httpx.Response(200, json={key: value for key, value in response.json().items() if key != "one_place"})

  with monkeypatch.context() as before:
    before.setattr(invites, "live_handle_members", lambda *_: [])
    before.setattr(invites, "federation_request", older)
    yield


def _join_twice(client, auth, db, peers, project, monkeypatch):
  """Two memberships of one person, and two accepted invitations on their own
  Möbius: what accepting twice left before the second one replaced the place."""
  first = _join(client, auth, peers, project)
  with _older_host(monkeypatch):
    second = _join(client, auth, peers, project)
  assert _people(client, auth, project) == (["@bob", "@bob"], [])
  return first, second


def test_accepting_again_makes_one_place_of_two_with_the_chats_of_both(client, auth, db, peers, project, monkeypatch):
  both = _join_twice(client, auth, db, peers, project, monkeypatch)
  chats = [_chat(client, auth, invite_id) for invite_id in both]
  passes = [_token(db, invite_id) for invite_id in both]
  now = _join(client, auth, peers, project)
  _tell_again()  # their Möbius leaves with both earlier passes
  assert _people(client, auth, project) == (["@bob"], [])
  assert [_opens(client, project, token) for token in passes] == [401, 401]
  assert _opens(client, project, _token(db, now)) == 200
  assert [row["id"] for row in _received(client, auth)] == [now]
  assert sorted(_chats(client, auth, now)) == sorted(chats)
  assert not [row.title for row in db.query(models.Notification) if "left" in row.title]


@pytest.mark.parametrize("updated_before_the_answer", [False, True])
def test_accepting_again_at_an_older_mobius_deletes_no_chats(
  client, auth, db, peers, project, monkeypatch, updated_before_the_answer,
):
  """It moved nothing, so leaving the earlier place would delete them. Nor is
  that place left when the answer comes only once that Möbius is updated."""
  first = _join(client, auth, peers, project)
  chat = _chat(client, auth, first)
  with _older_host(monkeypatch, answers=not updated_before_the_answer):
    _send(client, auth, peers, project)
    second = next(row["id"] for row in _received(client, auth) if row["status"] == "pending")
    if updated_before_the_answer:
      peers["me"] = "bob"
      assert client.post(f"/api/project-invites/{second}/accept", headers=auth).status_code == 502
    else:
      _accept(client, auth, peers, second)
  if updated_before_the_answer:
    _accept(client, auth, peers, second)
  _tell_again()
  assert _people(client, auth, project) == (["@bob", "@bob"], [])
  assert {row["id"] for row in _received(client, auth)} == {first, second}
  assert _chats(client, auth, first) == [chat]
  db.expire_all()
  assert db.get(models.Chat, chat).deleted_at is None
  # Both have the update by the next invitation: one place, with the chat.
  now = _join(client, auth, peers, project)
  _tell_again()
  assert _people(client, auth, project) == (["@bob"], [])
  assert [row["id"] for row in _received(client, auth)] == [now]
  assert _chats(client, auth, now) == [chat]


def test_an_answer_that_was_lost_still_says_the_place_was_moved(client, auth, peers, project, monkeypatch):
  first = _join(client, auth, peers, project)
  chat = _chat(client, auth, first)
  _send(client, auth, peers, project)
  second = next(row["id"] for row in _received(client, auth) if row["status"] == "pending")
  peer = invites.federation_request

  async def lost(method, url, **request):
    response = await peer(method, url, **request)
    if url.endswith("/redeem"):
      raise httpx.ReadTimeout("lost")
    return response

  with monkeypatch.context() as once:
    once.setattr(invites, "federation_request", lost)
    peers["me"] = "bob"
    assert client.post(f"/api/project-invites/{second}/accept", headers=auth).status_code == 502
  _accept(client, auth, peers, second)
  assert [row["id"] for row in _received(client, auth)] == [second]
  assert _chats(client, auth, second) == [chat]


def _two_people(client, auth, db, peers, project, monkeypatch):
  """An earlier @bob, on another Möbius, and the one who has the @handle now,
  each in the project."""
  theirs, mine = _join_twice(client, auth, db, peers, project, monkeypatch)
  earlier = db.query(models.ProjectMember).filter_by(project_id=project).order_by(models.ProjectMember.joined_at).first()
  earlier.relay_url = "https://earlier-bob.example/relay"
  db.commit()
  return theirs, mine


def _register(client, project, token, url):
  return client.post(
    f"/api/projects/{project}/agent-relay", headers={"Authorization": f"Bearer {token}"},
    json={"url": url, "secret": "s" * 43},
  )


def test_accepting_again_never_takes_over_another_persons_place_or_chats(client, auth, db, peers, project, monkeypatch):
  theirs, mine = _two_people(client, auth, db, peers, project, monkeypatch)
  chat, own = _chat(client, auth, theirs), _chat(client, auth, mine)
  token = _token(db, theirs)
  # The earlier Bob's own Möbius keeps this, not the one accepting.
  db.query(models.ReceivedProjectInvite).filter_by(id=theirs).delete()
  db.commit()
  now = _join(client, auth, peers, project)
  _tell_again()
  assert _chats(client, auth, now) == [own]
  assert _opens(client, project, token) == 200
  db.expire_all()
  assert db.get(models.Chat, chat).deleted_at is None


def test_naming_another_persons_mobius_before_accepting_opens_none_of_their_chats(
  client, auth, db, peers, project, monkeypatch,
):
  """Which Möbius is theirs is a member's own word, given at any time."""
  theirs, mine = _two_people(client, auth, db, peers, project, monkeypatch)
  chat = _chat(client, auth, theirs)
  _send(client, auth, peers, project)
  assert _register(client, project, _token(db, mine), "https://earlier-bob.example/relay").status_code == 200
  now = _accept(client, auth, peers)
  assert _chats(client, auth, now) == []
  opened = client.post(
    f"/api/projects/{project}/guest-chats/{chat}/embed-capability",
    headers={"Authorization": f"Bearer {_token(db, now)}"}, json={"instance_id": "guest-instance-0001"},
  )
  assert opened.status_code == 404


def test_registering_the_same_mobius_again_before_accepting_keeps_the_place(client, auth, db, peers, project):
  first = _join(client, auth, peers, project)
  chat = _chat(client, auth, first)
  _send(client, auth, peers, project)
  same = db.query(models.ProjectMember).filter_by(project_id=project).one().relay_url
  assert _register(client, project, _token(db, first), same).status_code == 200
  assert _chats(client, auth, _accept(client, auth, peers)) == [chat]


def test_an_invitation_sent_while_a_mobius_is_being_registered_is_untied_too(
  client, auth, db, peers, project, monkeypatch,
):
  """The check of the address asks the network, and can be made to take long."""
  theirs, mine = _two_people(client, auth, db, peers, project, monkeypatch)
  chat, token = _chat(client, auth, theirs), _token(db, mine)
  own = db.query(models.ProjectMember).filter(
    models.ProjectMember.project_id == project, models.ProjectMember.relay_url.notlike("%earlier-bob%"),
  ).one().relay_url
  assert _register(client, project, token, "https://earlier-bob.example/first").status_code == 200
  earlier = "https://earlier-bob.example/second"

  def slow(url):
    if url == earlier:
      assert _register(client, project, token, own).status_code == 200
      _send(client, auth, peers, project)

  monkeypatch.setattr(project_agent_relay, "validate_url_safe", slow)
  assert _register(client, project, token, earlier).status_code == 200
  monkeypatch.setattr(project_agent_relay, "validate_url_safe", lambda _url: None)
  assert chat not in _chats(client, auth, _accept(client, auth, peers))


def test_removing_someone_who_is_in_twice_ends_every_way_in(client, auth, db, peers, project):
  """Two memberships of one @handle, from before a second acceptance replaced
  the place they already had, and an invitation they have not answered."""
  invite_id = _join(client, auth, peers, project)
  token = _token(db, invite_id)
  shown = db.query(models.ProjectMember).filter_by(project_id=project).one()
  twin = models.ProjectMember(
    id="twin", project_id=project, display_name="@bob", role="maintainer", token_epoch=0, handle="bob",
    joined_at=now_naive_utc() + timedelta(seconds=5),
  )
  db.add(twin)
  db.commit()
  _send(client, auth, peers, project)
  assert _opens(client, project, token) == 200
  assert client.delete(f"/api/projects/{project}/members/twin", headers=auth).status_code == 204
  assert _people(client, auth, project) == ([], [])
  assert _opens(client, project, token) == 401
  db.expire_all()
  assert db.get(models.ProjectMember, shown.id).revoked_at is not None


def test_someone_new_to_a_handle_never_gets_the_earlier_persons_place(client, auth, db, peers, project):
  """@bob passed to someone else while the earlier Bob is still in the project."""
  earlier = _join(client, auth, peers, project)
  token, chat = _token(db, earlier), _chat(client, auth, earlier)
  # The new Bob's own Möbius, which never heard of the earlier one's place.
  db.query(models.ReceivedProjectInvite).delete()
  db.commit()
  peers["bob"] = "new-bob.example"
  now = _join(client, auth, peers, project)
  assert _chats(client, auth, now) == []
  assert client.get(f"/api/remote-projects/{now}/guest-chats/{chat}", headers=auth).status_code != 200
  assert _opens(client, project, token) == 401
  assert _people(client, auth, project) == (["@bob"], [])
  db.expire_all()
  assert db.get(models.Chat, chat).deleted_at is not None
  places = db.query(models.ProjectMember).filter_by(project_id=project).all()
  assert len(places) == 2 and sum(place.revoked_at is None for place in places) == 1


def test_a_place_no_mobius_is_known_for_is_not_taken_over_by_its_handle(client, auth, db, peers, project):
  peers["offline"] = ("/agent-relay",)
  first = _token(db, _join(client, auth, peers, project))
  _join(client, auth, peers, project)
  assert _opens(client, project, first) == 401
  assert _people(client, auth, project) == (["@bob"], [])


def test_an_earlier_person_has_no_way_back_into_a_place_someone_else_took_over(client, auth, db, peers, project):
  """The Möbius a member names as theirs is their own word: the earlier Bob
  named the one @bob passed to, so the new Bob takes over the place he had."""
  earlier = _join(client, auth, peers, project)
  [spent] = peers["spent"]
  pass_before = {"Authorization": f"Bearer {_token(db, earlier)}"}
  chat, frame = _chat(client, auth, earlier), "guest-instance-0001"
  opened = client.post(
    f"/api/projects/{project}/guest-chats/{chat}/embed-capability", headers=pass_before, json={"instance_id": frame},
  )
  session = client.post(
    "/api/app-chat-embeds/session", json={"instance_id": frame},
    headers={"Authorization": f"Bearer {opened.json()['capability']}"},
  )
  open_chat = {"Authorization": f"Bearer {session.json()['token']}", "X-Mobius-Embed-Instance": frame}
  assert client.get(f"/api/chats/{chat}", headers=open_chat).status_code == 200
  db.query(models.ProjectMember).update({"relay_url": "https://new-bob.example/relay"})
  db.query(models.ReceivedProjectInvite).delete()
  db.commit()
  peers["bob"] = "new-bob.example"
  _join(client, auth, peers, project)
  assert len(_people(client, auth, project)[0]) == 1
  assert client.get(f"/api/projects/{project}", headers=pass_before).status_code == 401
  assert client.post("/api/project-invites/redeem", json=spent).status_code == 410
  # The chat moved with the place, and the earlier session has no part in it.
  assert client.get(f"/api/chats/{chat}", headers=open_chat).status_code == 403


@pytest.mark.parametrize("path, body", [
  ("member-access/renew", None),
  ("agent-relay", {"url": "https://earlier-bob.example/relay", "secret": "e" * 43}),
  ("guest-chats", {}),
  ("guest-chats/{chat}/embed-capability", {"instance_id": "guest-instance-0001"}),
  ("member-access/leave", None),
])
def test_an_earlier_pass_let_in_just_before_accepting_reaches_nothing_after_it(
  client, auth, db, peers, project, path, body,
):
  """The pass was checked, and the rest of its request runs once the place
  has gone to whoever accepted."""
  from app.deps import get_project_principal, resolve_project_principal
  first = _join(client, auth, peers, project)
  chat, before = _chat(client, auth, first), _token(db, first)
  _send(client, auth, peers, project)
  back = []

  def let_in():
    with SessionLocal() as own:
      principal = resolve_project_principal(before, own)
    client.app.dependency_overrides.pop(get_project_principal)
    back.append(_accept(client, auth, peers))
    return principal

  client.app.dependency_overrides[get_project_principal] = let_in
  try:
    answer = client.post(f"/api/projects/{project}/{path.format(chat=chat)}", json=body)
  finally:
    client.app.dependency_overrides.pop(get_project_principal, None)
  if answer.status_code == 200 and "access_token" in answer.json():
    assert _opens(client, project, answer.json()["access_token"]) == 401
  elif answer.status_code == 200 and "capability" in answer.json():
    session = client.post(
      "/api/app-chat-embeds/session", json=body, headers={"Authorization": f"Bearer {answer.json()['capability']}"},
    )
    assert session.status_code == 401
  db.expire_all()
  [place] = db.query(models.ProjectMember).filter_by(project_id=project, revoked_at=None)
  assert urlsplit(place.relay_url).netloc == HOST
  assert _chats(client, auth, back[0]) == [chat]


def test_a_second_invitation_accepted_after_the_first_keeps_the_place_and_chats(client, auth, db, peers, project):
  """Both were delivered to the Möbius that has the place."""
  first = _join(client, auth, peers, project)
  chat = _chat(client, auth, first)
  sent = [_send(client, auth, peers, project)]
  other = models.ProjectInvite(
    id="other", project_id=project, token_hash="0" * 64, invitee_name="@bob", kind="handle", role="maintainer",
    accepted_member_id=db.get(models.ProjectInvite, sent[0]).accepted_member_id,
    expires_at=now_naive_utc() + timedelta(days=1),
  )
  db.add(other)
  db.commit()
  back = _accept(client, auth, peers)
  assert _chats(client, auth, back) == [chat]
  db.expire_all()
  [place] = db.query(models.ProjectMember).filter_by(project_id=project, revoked_at=None)
  assert db.get(models.ProjectInvite, "other").accepted_member_id == place.id


def test_accepting_before_the_delivery_has_answered_opens_the_place_they_have(client, auth, db, peers, project, monkeypatch):
  """Their screens and notification show the invitation before /inbox answers."""
  first = _join(client, auth, peers, project)
  chat = _chat(client, auth, first)
  accepted = []

  async def accept_at_once(*_args, **_kwargs):
    accepted.append(_accept(client, auth, peers))

  monkeypatch.setattr(invites, "notify_owner_async", accept_at_once)
  _send(client, auth, peers, project)
  assert _chats(client, auth, accepted[0]) == [chat]
  assert _people(client, auth, project) == (["@bob"], [])


def test_an_invitation_two_mobiuses_may_hold_opens_no_earlier_place(client, auth, db, peers, project, monkeypatch):
  _join(client, auth, peers, project)
  monkeypatch.setattr(invites, "resolve_handle_hosts", _two_hosts)
  real = invites.federation_request

  async def first_answer_is_lost(method, url, **kwargs):
    if urlsplit(url).netloc == "lost.example":
      raise httpx.ReadTimeout("no answer")
    return await real(method, url, **kwargs)

  monkeypatch.setattr(invites, "federation_request", first_answer_is_lost)
  sent = _send(client, auth, peers, project)
  db.expire_all()
  assert db.get(models.ProjectInvite, sent).accepted_member_id is None


async def _two_hosts(_db, _owner_id, handle):
  return ["lost.example", HOST] if handle == "bob" else [HOST]


def test_cancelling_an_invitation_cancels_every_one_that_person_has(client, auth, db, peers, project):
  first = _send(client, auth, peers, project)
  second = _send(client, auth, peers, project)
  # As two that were both left waiting once are.
  db.get(models.ProjectInvite, first).revoked_at = None
  db.commit()
  peers["me"] = "ana"
  assert client.delete(f"/api/projects/{project}/invites/{second}", headers=auth).status_code == 204
  assert _people(client, auth, project)[1] == []


# -- leaving ------------------------------------------------------------------------

def test_leaving_ends_the_membership_on_the_owners_mobius(client, auth, db, peers, project):
  invite_id = _join(client, auth, peers, project)
  token = _token(db, invite_id)
  assert _leave(client, auth, invite_id).status_code == 204
  assert _received(client, auth) == []
  assert _people(client, auth, project) == ([], [])
  assert _opens(client, project, token) == 401
  assert db.query(models.ReceivedProjectInvite).count() == 0
  assert "@bob left “Garden”" in [row.title for row in db.query(models.Notification)]


def test_a_place_that_is_gone_closes_its_tabs_on_every_open_screen(client, auth, db, peers, project, monkeypatch):
  seen = []
  monkeypatch.setattr("app.broadcast.get_system_broadcast", lambda: type("Screens", (), {"publish": lambda _self, event: seen.append(event)})())
  closed = lambda: [e["projectId"] for e in seen if e["type"] == "project_deleted"]
  first = _join(client, auth, peers, project)
  assert closed() == []
  second = _join(client, auth, peers, project)  # the older place gives way
  assert closed() == [f"remote-{first}"]
  assert _leave(client, auth, second).status_code == 204
  assert closed() == [f"remote-{first}", f"remote-{second}"]
  assert "project_invites_changed" in {e["type"] for e in seen}


def test_leaving_while_the_owners_mobius_is_away_is_told_later(client, auth, db, peers, project):
  invite_id = _join(client, auth, peers, project)
  peers["offline"] = ("/leave",)
  assert _leave(client, auth, invite_id).status_code == 204
  # Gone here at once, and nothing reaches it any more.
  assert _received(client, auth) == []
  assert client.get(f"/api/remote-projects/{invite_id}", headers=auth).status_code == 404
  assert db.query(models.AgentRelayGrant).count() == 0
  assert client.delete(f"/api/project-invites/{invite_id}", headers=auth).status_code == 404
  assert _people(client, auth, project) == (["@bob"], [])

  peers["offline"] = ()
  _tell_again()
  assert _people(client, auth, project) == ([], [])
  db.expire_all()
  assert db.query(models.ReceivedProjectInvite).count() == 0


def test_leaving_answers_before_the_owners_mobius_does(client, auth, db, peers, project, monkeypatch):
  invite_id = _join(client, auth, peers, project)
  seen = []
  monkeypatch.setattr("app.broadcast.get_system_broadcast", lambda: type("Screens", (), {"publish": lambda _self, event: seen.append(event["type"])})())
  real = remote_project_access.federation_request

  async def leave():
    answers = asyncio.Event()

    async def slow(method, url, **kwargs):
      await answers.wait()
      return await real(method, url, **kwargs)

    monkeypatch.setattr(remote_project_access, "federation_request", slow)
    left = await asyncio.wait_for(invites.remove_received_invite(invite_id, None), 2)
    assert left.status_code == 204 and {"project_deleted", "project_invites_changed"} <= set(seen)
    assert _received(client, auth) == [] and _people(client, auth, project) == (["@bob"], [])  # not told yet
    answers.set()
    await asyncio.gather(*remote_project_access._telling)

  asyncio.run(leave())
  assert _people(client, auth, project) == ([], [])


def test_a_late_leave_keeps_an_invitation_sent_since(client, auth, peers, project):
  invite_id = _join(client, auth, peers, project)
  peers["offline"] = ("/leave",)
  _leave(client, auth, invite_id)
  peers["offline"] = ()
  _send(client, auth, peers, project)
  _tell_again()
  assert _people(client, auth, project) == ([], ["@bob"])
  back = _accept(client, auth, peers)
  assert _people(client, auth, project) == (["@bob"], [])
  assert client.get(f"/api/remote-projects/{back}", headers=auth).status_code == 200


def test_leaving_keeps_an_invitation_not_answered_yet(client, auth, peers, project):
  first = _join(client, auth, peers, project)
  _send(client, auth, peers, project)
  assert _leave(client, auth, first).status_code == 204
  _accept(client, auth, peers)
  assert _people(client, auth, project) == (["@bob"], [])


def test_a_leave_already_on_its_way_cannot_end_the_place_they_came_back_to(client, auth, db, peers, project):
  first = _join(client, auth, peers, project)
  chat = _chat(client, auth, first)
  peers["offline"] = ("/leave",)
  _leave(client, auth, first)
  on_its_way = remote_project_access._still_leaving()
  peers["offline"] = ()
  back = _join(client, auth, peers, project)
  for due in on_its_way:
    asyncio.run(remote_project_access._tell_left(due))
  assert _chats(client, auth, back) == [chat]
  assert _people(client, auth, project) == (["@bob"], [])


def test_a_leave_let_in_just_before_they_came_back_ends_nothing(client, auth, db, peers, project, monkeypatch):
  first = _join(client, auth, peers, project)
  chat, before = _chat(client, auth, first), _token(db, first)
  back = []
  end = project_member_access.end_project_membership

  def overtaken(*args, **kwargs):
    back.append(_join(client, auth, peers, project))
    return end(*args, **kwargs)

  monkeypatch.setattr(project_member_access, "end_project_membership", overtaken)
  left = client.post(
    f"/api/projects/{project}/member-access/leave", headers={"Authorization": f"Bearer {before}"},
  )
  assert left.status_code == 204
  assert _chats(client, auth, back[0]) == [chat]
  assert _people(client, auth, project) == (["@bob"], [])
  assert not [row for row in db.query(models.Notification) if "left" in row.title]


@pytest.mark.parametrize("left_while_away", [False, True])
def test_coming_back_under_a_new_handle_ends_the_place_under_the_old_one(
  client, auth, db, peers, project, left_while_away,
):
  """@bob became @rob on the same Möbius. The host knows the two only as two
  people, so the guest's Möbius ends the earlier place with its own pass."""
  first = _join(client, auth, peers, project)
  chat, before = _chat(client, auth, first), _token(db, first)
  if left_while_away:
    peers["offline"] = ("/leave",)
    _leave(client, auth, first)
    peers["offline"] = ()
  peers["guest"] = "rob"
  now = _join(client, auth, peers, project)
  assert [row["id"] for row in _received(client, auth)] == [now]
  _tell_again()
  assert _people(client, auth, project) == (["@rob"], [])
  assert _opens(client, project, before) == 401
  db.expire_all()
  assert db.get(models.Chat, chat).deleted_at is not None
  assert _leave(client, auth, now).status_code == 204
  assert _people(client, auth, project) == ([], [])


@pytest.mark.parametrize("claimed", [None, "https://earlier-bob.example/relay"])
def test_leaving_never_ends_another_persons_place(client, auth, db, peers, project, monkeypatch, claimed):
  """An earlier @bob is still in the project, whatever Möbius the one who has
  the @handle now says is theirs."""
  theirs, mine = _two_people(client, auth, db, peers, project, monkeypatch)
  chat, token = _chat(client, auth, theirs), _token(db, theirs)
  if claimed:
    assert _register(client, project, _token(db, mine), claimed).status_code == 200
  _leave(client, auth, mine)
  assert _people(client, auth, project) == (["@bob"], [])
  assert _opens(client, project, token) == 200
  db.expire_all()
  assert db.get(models.Chat, chat).deleted_at is None


def test_each_place_of_someone_in_the_project_twice_ends_as_they_leave_it(
  client, auth, db, peers, project, monkeypatch,
):
  first, second = _join_twice(client, auth, db, peers, project, monkeypatch)
  _leave(client, auth, second)
  assert _people(client, auth, project) == (["@bob"], [])
  assert [row["id"] for row in _received(client, auth)] == [first]
  _leave(client, auth, first)
  assert _people(client, auth, project) == ([], [])


def test_coming_back_forgets_a_leave_not_yet_told(client, auth, db, peers, project):
  invite_id = _join(client, auth, peers, project)
  peers["offline"] = ("/leave",)
  _leave(client, auth, invite_id)
  peers["offline"] = ()
  _send(client, auth, peers, project)
  back = _accept(client, auth, peers)
  _tell_again()
  assert _people(client, auth, project) == (["@bob"], [])
  assert client.get(f"/api/remote-projects/{back}", headers=auth).status_code == 200


def test_a_leave_whose_pass_ran_out_is_forgotten(client, auth, db, peers, project):
  invite_id = _join(client, auth, peers, project)
  peers["offline"] = ("/leave",)
  _leave(client, auth, invite_id)
  db.expire_all()
  db.get(models.ReceivedProjectInvite, invite_id).access_expires_at = now_naive_utc() - timedelta(minutes=1)
  db.commit()
  _tell_again()
  db.expire_all()
  assert db.query(models.ReceivedProjectInvite).count() == 0


def _tell_again():
  async def told():
    for due in remote_project_access._still_leaving():
      await remote_project_access._tell_left(due)
  asyncio.run(told())


def test_a_project_they_were_removed_from_is_marked_once_opened(client, auth, db, peers, project):
  invite_id = _join(client, auth, peers, project)
  member = db.query(models.ProjectMember).filter_by(project_id=project).one()
  peers["me"] = "ana"
  client.delete(f"/api/projects/{project}/members/{member.id}", headers=auth)
  assert _received(client, auth)[0]["access_expired"] is False
  assert client.get(f"/api/remote-projects/{invite_id}", headers=auth).status_code == 403
  assert _received(client, auth)[0]["access_expired"] is True


def test_a_deleted_project_keeps_its_place_in_the_list_while_it_can_come_back(client, auth, peers, project):
  invite_id = _join(client, auth, peers, project)
  assert client.delete(f"/api/projects/{project}", headers=auth).status_code in (200, 204)
  assert client.get(f"/api/remote-projects/{invite_id}", headers=auth).status_code == 404
  assert _received(client, auth)[0]["access_expired"] is False


# -- the guest's own AI -------------------------------------------------------------

def test_looking_at_the_chats_connects_the_guests_ai_when_joining_could_not(client, auth, db, peers, project):
  peers["offline"] = ("/agent-relay",)
  invite_id = _join(client, auth, peers, project)
  chats = f"/api/remote-projects/{invite_id}/guest-chats"
  refused = client.get(chats, headers=auth)
  assert refused.status_code == 403 and "Try again" in refused.json()["detail"]

  peers["offline"] = ()
  assert client.get(chats, headers=auth).status_code == 200
  assert client.post(chats, headers=auth, json={}).status_code == 201
  # Registered once: the chats that follow ask the host for nothing more.
  registrations = [path for path in peers["calls"] if path.endswith("/agent-relay")]
  assert len(registrations) == 3  # joining, the refused look, the one that worked


def test_two_looks_at_once_register_the_relay_once(client, auth, db, peers, project, monkeypatch):
  peers["offline"] = ("/agent-relay",)
  invite_id = _join(client, auth, peers, project)
  sent = []

  async def host(_method, _url, *, json, **_):
    sent.append(json["secret"])
    await asyncio.sleep(0.05)
    return httpx.Response(200, json={"ok": True})

  monkeypatch.setattr(agent_relay, "federation_request", host)

  async def both():
    await asyncio.gather(agent_relay.ensure_registered(invite_id), agent_relay.ensure_registered(invite_id))

  asyncio.run(both())
  assert len(sent) == 1
  assert agent_relay.grant_for_secret(db, sent[0]) is not None


# -- what the owner's list shows ----------------------------------------------------

def test_the_project_list_says_which_projects_are_shared(client, auth, peers, project):
  client.post("/api/projects", headers=auth, json={"name": "Alone", "template_id": "blank"})

  def shared():
    return {row["name"]: row["shared"] for row in client.get("/api/projects", headers=auth).json()}

  _send(client, auth, peers, project)
  assert shared() == {"Garden": False, "Alone": False}
  invite_id = _accept(client, auth, peers)
  assert shared() == {"Garden": True, "Alone": False}
  assert client.get(f"/api/projects/{project}", headers=auth).json()["shared"] is True
  _leave(client, auth, invite_id)
  assert shared() == {"Garden": False, "Alone": False}
