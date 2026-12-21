"""Boot's show step and the block site around a restart.

Boot shows what a crashed or interrupted turn asked
(`startup._report_unshown_owner_requests`). A turn parked to resume by
itself (the restart drain's park, a short automatic retry, a limit park that
retries) is left to the resumed turn's end, as the park itself showed
nothing: showing at boot would flash the block in just before the resume
steps it aside. A parked turn is never treated as stopped.
"""
from types import SimpleNamespace

import pytest

from app import models, owner_input_requests as requests, restart_ledger
from app.chat_writer import ReconcileStartupChat, get_writer
from app.database import SessionLocal
from app.timeutil import now_naive_utc
from tests import owner_input_fixtures as inputs
from tests.owner_input_fixtures import boot, isolated_restart_source, no_wake  # noqa: F401


def _report() -> None:
  from app.startup import _report_unshown_owner_requests
  _report_unshown_owner_requests(SimpleNamespace(logger=SimpleNamespace(warning=lambda *_: None)))


def _park(run_id: str, reason: str, *, nonce: str | None = None, chat_id: str | None = None,
          auto_limit: bool | None = None) -> None:
  with SessionLocal() as session:
    run = session.get(models.ChatRun, run_id)
    run.status, run.park_reason, run.parked_until = "parked", reason, now_naive_utc()
    run.restart_nonce = nonce
    if auto_limit is not None:
      session.get(models.Chat, chat_id).auto_resume_on_limit = auto_limit
    session.commit()


async def _ask_then_park(client, chat, db, monkeypatch, reason: str, **park) -> None:
  """A finished turn, then one that asks a question and a restart and parks."""
  await inputs.complete_turn(chat.id, monkeypatch, f"input-{chat.id}", db=db)
  agent = inputs.start_run(db, chat.id, "rt-park")
  assert inputs.edit(client, chat.id, agent, op="add", key="tone", prompt="How formal?").status_code == 200
  assert inputs.edit(client, chat.id, agent, op="add", key="reload", kind="restart").status_code == 200
  _park("rt-park", reason, chat_id=chat.id, **park)
  assert inputs.request_row("tone").shown_revision is None


def _restart_wait():
  return inputs.wait_row(requests.restart_wait_id(inputs.request_row("reload").id))


@pytest.fixture
def run_auth(chat, db):
  return inputs.start_run(db, chat.id, f"input-{chat.id}", "Ship it")


@pytest.mark.asyncio
async def test_boot_leaves_a_restart_park_that_resumes_by_itself_to_its_resumed_turn(
  client, chat, db, run_auth, monkeypatch, no_wake, boot,
):
  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: "planned-boot")
  await _ask_then_park(client, chat, db, monkeypatch, "restart", nonce="planned-boot")
  with SessionLocal() as session:
    assert session.get(models.Chat, chat.id).auto_resume_on_restart
  _report()
  assert inputs.request_row("tone").shown_revision is None
  assert inputs.request_row("reload").shown_revision is None
  assert _restart_wait() is None, "no wait bound to the parked run, cancelled or not"
  with SessionLocal() as session:
    assert session.get(models.ChatRun, "rt-park").status == "parked"


@pytest.mark.parametrize("reason", ["model_capacity", "memory"])
@pytest.mark.asyncio
async def test_boot_leaves_a_short_automatic_retry_park_to_its_resumed_turn(
  client, chat, db, run_auth, monkeypatch, no_wake, boot, reason,
):
  await _ask_then_park(client, chat, db, monkeypatch, reason)
  _report()
  assert inputs.request_row("tone").shown_revision is None
  assert _restart_wait() is None


@pytest.mark.asyncio
async def test_boot_never_cancels_the_restart_of_a_limit_park_that_retries(
  client, chat, db, run_auth, monkeypatch, no_wake, boot,
):
  # The park showed the question; the restart waits for the resumed turn's
  # end (test_a_turn_that_parks_shows_what_it_asked_at_the_park_but_a_restart_waits).
  await _ask_then_park(client, chat, db, monkeypatch, "usage_limit", auto_limit=True)
  _report()
  assert inputs.request_row("reload").shown_revision is None
  assert _restart_wait() is None


@pytest.mark.asyncio
async def test_boot_shows_a_park_that_waits_for_the_owner_but_never_as_stopped(
  client, chat, db, run_auth, monkeypatch, no_wake, boot,
):
  # A restart park whose boot was not the planned one retires to manual
  # recovery: nothing resumes it, so what it asked is shown now.
  monkeypatch.setattr(restart_ledger, "authorized_restart_nonce", lambda: "other-boot")
  await _ask_then_park(client, chat, db, monkeypatch, "restart", nonce="planned-boot")
  _report()
  assert inputs.request_row("tone").shown_revision == 1
  assert [entry["key"] for entry in inputs.shown(chat.id)] == ["tone"]
  # The restart stays unshown, with no wait: none cancelled, none bound to
  # the parked run.
  assert inputs.request_row("reload").shown_revision is None
  assert _restart_wait() is None
  with SessionLocal() as session:
    assert session.get(models.ChatRun, "rt-park").status == "parked"


@pytest.mark.asyncio
async def test_boot_still_shows_what_an_interrupted_turn_asked(
  client, chat, db, run_auth, monkeypatch, no_wake, boot,
):
  await inputs.complete_turn(chat.id, monkeypatch, f"input-{chat.id}", db=db)
  agent = inputs.start_run(db, chat.id, "rt-crashed")
  assert inputs.edit(client, chat.id, agent, op="add", key="tone", prompt="How formal?").status_code == 200
  with SessionLocal() as session:
    session.get(models.ChatRun, "rt-crashed").status = "interrupted"
    session.commit()
  _report()
  assert inputs.request_row("tone").shown_revision == 1


def _messages(chat_id):
  from app import transcript_rows
  with SessionLocal() as session:
    return list(transcript_rows.iterate(session, session.get(models.Chat, chat_id)))


def _head(client, auth, chat_id):
  view = client.get(f"/api/chats/{chat_id}/runtime", headers=auth).json()
  return view["owner_block_run_id"], view["owner_requests_version"]


@pytest.mark.asyncio
async def test_boot_reconcile_moves_the_site_to_the_parked_restart_run_and_bumps(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  assert inputs.edit(client, chat.id, run_auth, op="add", key="tone", prompt="How formal?").status_code == 200
  await inputs.complete_turn(chat.id, monkeypatch, f"input-{chat.id}", db=db)
  _site, version = _head(client, auth, chat.id)
  assert inputs.start_turn(chat.id, "rt-x")
  get_writer().submit(ReconcileStartupChat(
    chat_id=chat.id, messages=_messages(chat.id), running_run_ids=("rt-x",),
    restart_run_id="rt-x", recovered_at=now_naive_utc(),
  )).result(timeout=5)
  with SessionLocal() as session:
    run = session.get(models.ChatRun, "rt-x")
    assert (run.status, run.park_reason) == ("parked", "restart")
  site, later = _head(client, auth, chat.id)
  assert site == "rt-x" and later > version


def _version(chat_id: str) -> int:
  with SessionLocal() as session:
    return session.get(models.Chat, chat_id).owner_requests_version


@pytest.mark.asyncio
async def test_a_site_move_with_nothing_shown_open_still_advances_the_version_quietly(
  client, auth, chat, db, run_auth, monkeypatch, no_wake,
):
  # The restart drain parks the answer's turn when no shown request is open
  # (all answered). Unbumped, the site moved at an equal version, which a view
  # that read the old site refuses as a disagreement, and requests shown
  # later were drawn at the old site.
  await inputs.complete_turn(chat.id, monkeypatch, f"input-{chat.id}", db=db)
  site, version = _head(client, auth, chat.id)
  assert inputs.start_turn(chat.id, "rt-quiet")
  published = []
  monkeypatch.setattr("app.chat.publish_owner_requests_changed", published.append)
  with SessionLocal() as session:
    session.get(models.ChatRun, "rt-quiet").status = "parked"
    session.commit()
  moved, later = _head(client, auth, chat.id)
  assert (site, moved) == (f"input-{chat.id}", "rt-quiet")
  assert later == version + 1, "the version covers the site"
  assert published == [], "nothing on screen changed, so nothing is pushed"


@pytest.mark.asyncio
async def test_boot_reconcile_rebuilding_the_barring_marker_advances_the_version(chat, db):
  # The marker decides `hidden` in the projection, so a change to it is a
  # change to what the owner is shown, even with no run to close.
  with SessionLocal() as session:
    session.get(models.Chat, chat.id).pending_question_id = "lost-card"
    session.commit()
  before = _version(chat.id)
  get_writer().submit(ReconcileStartupChat(
    chat_id=chat.id, messages=_messages(chat.id), recovered_at=now_naive_utc(),
  )).result(timeout=5)
  with SessionLocal() as session:
    assert session.get(models.Chat, chat.id).pending_question_id is None
  assert _version(chat.id) == before + 1
  # Unchanged, it bumps nothing.
  get_writer().submit(ReconcileStartupChat(
    chat_id=chat.id, messages=_messages(chat.id), recovered_at=now_naive_utc(),
  )).result(timeout=5)
  assert _version(chat.id) == before + 1
