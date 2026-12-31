"""Joining a project by link: the names people may use, and the invitations
the link route may spend (``routes/projects.redeem_project_invite``)."""

from __future__ import annotations

import threading
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from sqlalchemy import text

from app import models
from app.routes import identity, project_handle_invites, projects
from app.timeutil import now_naive_utc


@pytest.fixture(autouse=True)
def no_handle_known(monkeypatch):
  """Each test starts as Möbius does: with no lookup of the owner's handle."""
  monkeypatch.setattr(projects, "_owner_labels", {})


def _project(client, auth, name="Shared"):
  return client.post("/api/projects", headers=auth, json={"name": name, "template_id": "blank"}).json()["id"]


def _invite(client, auth, project, invitee_name="Guest"):
  invite = client.post(f"/api/projects/{project}/invites", headers=auth, json={"invitee_name": invitee_name})
  assert invite.status_code in (200, 201), invite.text
  return invite.json()


def _secret(invite):
  return urlsplit(invite["join_url"]).fragment


def _join(client, secret, name):
  return client.post("/api/projects/invites/redeem", json={"invite": secret, "display_name": name})


def _member(client, auth, project, name):
  body = _join(client, _secret(_invite(client, auth, project)), name)
  assert body.status_code == 200, body.text
  return body.json()["member_id"]


def test_names_that_pose_as_someone_else_are_refused_and_the_link_still_works(client, auth, db):
  project = _project(client, auth)
  _member(client, auth, project, "Sam")
  handle_member = _member(client, auth, project, "Placeholder")
  # What accepting by @handle makes a member.
  row = db.get(models.ProjectMember, handle_member)
  row.display_name, row.handle = "@ana", "ana"
  db.commit()
  owner = db.query(models.Owner).first()
  secret = _secret(_invite(client, auth, project))
  for name in ["@ana", "ana", "Sam (owner)", "OWNER", "Möbius", "Project agent", "sam", " S\u200bam ", owner.username]:
    refused = _join(client, secret, name)
    assert refused.status_code == 422, (name, refused.text)
    assert isinstance(refused.json()["detail"], str)
  # None of those spent the invitation.
  joined = _join(client, secret, "Samira")
  assert joined.status_code == 200, joined.text


def test_invisible_characters_are_taken_out_of_a_name(client, auth, db):
  project = _project(client, auth)
  member_id = _member(client, auth, project, "Ka\u200bt\u202e  Lee")
  db.expire_all()
  assert db.get(models.ProjectMember, member_id).display_name == "Kat Lee"


# Each shows nothing, and none is a control or format character.
BLANKS = [
  "\u034f", "\u115f", "\u17b4", "\u180b", "\u2065", "\u2800", "\u3164", "\uffa0", "\ufe0f", "\ufff0", "\ufff8",
  "\U000e0100",
]


@pytest.mark.parametrize("blank", BLANKS, ids=lambda blank: f"U+{ord(blank):04X}")
def test_a_blank_character_never_makes_a_taken_or_reserved_name_new(client, auth, db, blank):
  project = _project(client, auth)
  _member(client, auth, project, "Sam")
  owner = db.query(models.Owner).first()
  secret = _secret(_invite(client, auth, project))
  for name in [f"Sam{blank}", f"S{blank}am", f"{blank}@ana", f"own{blank}er", f"Mo{blank}\u0308bius",
               f"{owner.username}{blank}", blank, f" {blank} "]:
    refused = _join(client, secret, name)
    assert refused.status_code == 422, (ascii(name), refused.text)
  joined = _join(client, secret, f"Sam{blank}ira")
  assert joined.status_code == 200, joined.text
  assert db.get(models.ProjectMember, joined.json()["member_id"]).display_name == "Samira"


@pytest.mark.parametrize("name", ["José", "علی", "김민수", "ខេមរា", "ᠪᠠᠲᠤ", "山田 太郎", "Zoë 🌻"])
def test_ordinary_names_are_kept_as_typed(client, auth, db, name):
  member_id = _member(client, auth, _project(client, auth), name)
  assert db.get(models.ProjectMember, member_id).display_name == name


def test_an_invitation_addressed_to_a_handle_is_not_spent_by_link(client, auth, db):
  from app.routes.projects import _issue_project_invite

  project = _project(client, auth)
  invite = _issue_project_invite(db, db.get(models.Project, project), "@ana", kind="handle")
  refused = _join(client, _secret(invite), "Ana")
  assert refused.status_code == 410
  db.expire_all()
  assert db.get(models.ProjectInvite, invite["id"]).consumed_at is None


@pytest.mark.parametrize("label", ["@sam", "@ @sam", " @@ sam", "\u200b@sam", "\uff20sam"])
def test_a_link_works_whatever_its_label_and_never_reads_as_a_handle(client, auth, label):
  project = _project(client, auth)
  invite = _invite(client, auth, project, invitee_name=label)
  assert invite["invitee_name"] == "sam"
  assert _join(client, _secret(invite), "Sam").status_code == 200


def test_a_link_made_before_invitations_kept_their_kind_still_works(client, auth, db):
  """Its label could start with an @ then."""
  project = _project(client, auth)
  invite = _invite(client, auth, project)
  row = db.get(models.ProjectInvite, invite["id"])
  row.kind, row.invitee_name = None, "@sam"
  db.commit()
  assert _join(client, _secret(invite), "Sam").status_code == 200


def test_a_name_saved_before_names_were_cleaned_is_still_taken(client, auth, db):
  project = _project(client, auth)
  member = _member(client, auth, project, "Placeholder")
  secret = _secret(_invite(client, auth, project))
  # Decomposed, doubly spaced, fullwidth, and holding an invisible mark.
  for saved, typed in [("Jose\u0301  Diaz", "Jos\u00e9 Diaz"), ("\uff33am", "Sam"), ("K\u200bim", "kim"), ("Stra\u00dfe", "STRASSE")]:
    db.get(models.ProjectMember, member).display_name = saved
    db.commit()
    refused = _join(client, secret, typed)
    assert refused.status_code == 422 and "already uses that name" in refused.json()["detail"], typed
    db.expire_all()
    assert db.get(models.ProjectMember, member).display_name == saved
  owner = db.query(models.Owner).first()
  owner.username = "Le\u0301na  B"
  db.commit()
  assert "owner" in _join(client, secret, "L\u00e9na b").json()["detail"]


def test_two_guests_joining_at_once_never_share_a_name(client, auth, monkeypatch):
  project = _project(client, auth)
  secrets = [_secret(_invite(client, auth, project)) for _ in range(2)]
  # Both are past everything that comes before the check when either makes it.
  both, names = threading.Barrier(2, timeout=20), projects._owner_names
  monkeypatch.setattr(projects, "_owner_names", lambda owner_id: (names(owner_id), both.wait())[0])
  answers = {}

  def join(secret):
    answers[secret] = _join(client, secret, "Sam")

  threads = [threading.Thread(target=join, args=(secret,)) for secret in secrets]
  for thread in threads:
    thread.start()
  for thread in threads:
    thread.join(30)
  assert sorted(answer.status_code for answer in answers.values()) == [200, 422]
  monkeypatch.setattr(projects, "_owner_names", names)
  refused = next(secret for secret, answer in answers.items() if answer.status_code == 422)
  assert _join(client, refused, "Sam B").status_code == 200


def test_the_owners_handle_is_known_without_anyone_opening_people(client, auth, monkeypatch):
  handles = {"now": "lena_b"}

  async def handle(_db, _owner):
    if handles["now"] is None:
      raise RuntimeError("account service down")
    return handles["now"]

  monkeypatch.setattr(identity, "owner_handle", handle)
  project = _project(client, auth)
  secret = _secret(_invite(client, auth, project))

  # Nothing looked it up yet (Möbius just started).
  assert "owner" in _join(client, secret, "Lena_B").json()["detail"]
  # Renamed since: the new handle counts at once and the old one is free,
  # though People still shows what it remembers.
  assert client.get(f"/api/projects/{project}/collaboration", headers=auth).status_code == 200
  handles["now"] = "lena_c"
  assert "owner" in _join(client, secret, "lena_c").json()["detail"]
  assert _join(client, _secret(_invite(client, auth, project)), "lena_b").status_code == 200
  # The service cannot say: the last handle it gave still counts, and nobody
  # is kept out by the outage.
  handles["now"] = None
  assert "owner" in _join(client, secret, "lena_c").json()["detail"]
  assert _join(client, secret, "lena_d").status_code == 200


@pytest.mark.parametrize("route", ["link", "handle"])
def test_an_invitation_that_expires_while_someone_joins_is_not_spent(client, auth, db, monkeypatch, route):
  project = _project(client, auth)
  invite = _invite(client, auth, project)
  late = timedelta(0)
  module = projects if route == "link" else project_handle_invites
  monkeypatch.setattr(module, "now_naive_utc", lambda: now_naive_utc() + late)

  def wait_for_the_lock(statement):
    nonlocal late
    late = timedelta(days=30)
    return text(statement)

  monkeypatch.setattr(module, "text", wait_for_the_lock)
  if route == "link":
    answer = _join(client, _secret(invite), "Sam")
  else:
    db.get(models.ProjectInvite, invite["id"]).kind = "handle"
    db.commit()
    answer = client.post("/api/project-invites/redeem", json={"invite": _secret(invite), "redeem_key": "k" * 43})
  assert late, "it got as far as the lock"
  assert answer.status_code == 410, answer.text
  db.expire_all()
  assert db.get(models.ProjectInvite, invite["id"]).consumed_at is None
  assert db.query(models.ProjectMember).filter_by(project_id=project).count() == 0


def test_joining_never_waits_long_for_the_owners_handle(client, auth, monkeypatch):
  import asyncio

  async def stuck(_db, _owner):
    await asyncio.sleep(60)

  monkeypatch.setattr(identity, "owner_handle", stuck)
  monkeypatch.setattr(projects, "_OWNER_LABEL_WAIT", 0.05)
  project = _project(client, auth)
  assert _join(client, _secret(_invite(client, auth, project)), "Sam").status_code == 200
