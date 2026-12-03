"""Notification copies wait per channel: a slow service delays only its own channel.

Every send here is a fake ``_post`` in the test process; nothing leaves it.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app import models, notification_channels as channels

SLACK = "https://hooks.slack.com/services/T000/B000/slowsecret"
OTHERS = [f"https://hooks.slack.com/services/T00{i}/B00{i}/fastsecret{i}" for i in range(1, 10)]


class Gate:
  """A fake service per link: records posts, and can hold one link's sends."""

  def __init__(self):
    self.posts = []
    self.held = set()
    self.entered = threading.Event()
    self.release = threading.Event()
    self.lock = threading.Lock()

  def post(self, url, payload):
    if url in self.held:
      self.entered.set()
      assert self.release.wait(10), "test never released the held service"
    with self.lock:
      self.posts.append((url, payload))

  def to(self, url):
    with self.lock:
      return [payload for posted, payload in self.posts if posted == url]


@pytest.fixture
def gate(monkeypatch):
  gate = Gate()
  monkeypatch.setattr(channels, "validate_url_safe", lambda url: (url, "host", "host"))
  monkeypatch.setattr(channels, "_post", gate.post)
  yield gate
  gate.release.set()
  _drain()


def _drain(timeout=10):
  deadline = time.monotonic() + timeout
  while channels._QUEUES:
    assert time.monotonic() < deadline, f"queues never drained: {list(channels._QUEUES)}"
    time.sleep(0.01)


def _add(client, auth, url, **body):
  response = client.post("/api/channels", headers=auth, json={"url": url, **body})
  assert response.status_code == 201, response.text
  return response.json()


def _message(n, source_id="1"):
  return channels.Message(
    title=f"Notification {n}", body=f"text {n}", url="https://mobius.test/shell/",
    notification_id=f"n{n}", source_type="app", source_id=source_id,
  )


def _selected(db, source_id="1"):
  owner = db.query(models.Owner).one()
  return channels.channels_for(db, owner.id, "app", source_id)


def _wait_until(predicate, timeout=10):
  deadline = time.monotonic() + timeout
  while not predicate():
    assert time.monotonic() < deadline
    time.sleep(0.01)


def test_a_slow_channel_does_not_hold_up_the_others(client, auth, db, gate):
  _add(client, auth, SLACK)
  for url in OTHERS:
    _add(client, auth, url)
  gate.held.add(SLACK)

  selected = _selected(db)
  for n in range(3):
    channels.send_later(selected, _message(n))

  # Nine channels get all three copies while the tenth service still hangs.
  _wait_until(lambda: all(len(gate.to(url)) == 3 for url in OTHERS))
  assert gate.to(SLACK) == []
  gate.release.set()
  _drain()
  assert len(gate.to(SLACK)) == 3


def test_overflow_becomes_one_exact_title_only_count_and_waiting_stays_bounded(
  client, auth, db, gate,
):
  channel = _add(client, auth, SLACK, include_body=True)
  gate.held.add(SLACK)
  selected = _selected(db)
  channels.send_later(selected, _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 35):
    channels.send_later(selected, _message(n))

  queue = channels._QUEUES[channel["id"]]
  assert len(queue.waiting) == channels._WAITING_PER_CHANNEL
  assert queue.count == 34 - channels._WAITING_PER_CHANNEL
  gate.release.set()
  _drain()

  texts = [payload["text"] for payload in gate.to(SLACK)]
  assert len(texts) == 1 + 1 + channels._WAITING_PER_CHANNEL
  assert texts[0].startswith("*Notification 0*")
  # The count goes out next, title only, linking to Möbius rather than to any one item.
  assert texts[1].startswith("*24 more notifications are in Möbius*")
  assert "weren't copied one by one" in texts[1]
  assert "|Open in Möbius>" in texts[1]
  assert [text.split("\n")[0] for text in texts[2:]] == [f"*Notification {n}*" for n in range(1, 11)]
  assert channels._QUEUES == {}


def test_counts_are_exact_under_concurrent_producers(client, auth, db, gate):
  channel = _add(client, auth, SLACK)
  gate.held.add(SLACK)
  selected = _selected(db)
  channels.send_later(selected, _message(0))
  assert gate.entered.wait(5)
  with ThreadPoolExecutor(max_workers=16) as pool:
    list(pool.map(lambda n: channels.send_later(selected, _message(n)), range(1, 81)))

  queue = channels._QUEUES[channel["id"]]
  assert len(queue.waiting) + queue.count == 80
  gate.release.set()
  _drain()
  assert gate.to(SLACK)[1]["text"].startswith("*70 more notifications are in Möbius*")


def test_counts_and_waiting_copies_take_turns_under_sustained_overflow():
  queue = channels._ChannelQueue()
  queue.waiting.extend(_message(n) for n in range(3))
  queue.count = 5
  kinds = []
  for _ in range(3):
    step = channels._take_step(queue)
    kinds.append(step[0])
    channels._count_overflow(queue, None)  # more keep arriving
  assert kinds == ["count", "copy", "count"]


_OMITTED = (
  "4 notifications weren't copied here because the channel's settings changed "
  "while they waited; they are in Möbius."
)


def _activity(client, auth, channel):
  response = client.get(f"/api/channels/{channel['id']}/activity", headers=auth)
  assert response.status_code == 200, response.text
  return response.json()


def test_a_count_under_a_changed_app_choice_is_reported_not_sent(client, auth, db, gate):
  channel = _add(client, auth, SLACK, app_ids=[1])
  gate.held.add(SLACK)
  selected = _selected(db)
  channels.send_later(selected, _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 15):
    channels.send_later(selected, _message(n))
  assert client.patch(f"/api/channels/{channel['id']}", headers=auth, json={"app_ids": [2]}).status_code == 200
  gate.release.set()
  _drain()

  # Only the first copy went; the waiting ones no longer match, and no number
  # that might count another app's notifications is sent.
  assert len(gate.to(SLACK)) == 1
  assert _OMITTED in [item["error"] for item in _activity(client, auth, channel)]


def test_an_omitted_count_stays_in_activity_after_a_later_successful_copy(client, auth, db, gate):
  channel = _add(client, auth, SLACK, app_ids=[1])
  gate.held.add(SLACK)
  selected = _selected(db)
  channels.send_later(selected, _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 15):
    channels.send_later(selected, _message(n))
  # Any change to the app choice, even a wider one, means the count is not sent.
  assert client.patch(
    f"/api/channels/{channel['id']}", headers=auth, json={"app_ids": [1, 2]},
  ).status_code == 200
  gate.release.set()
  _drain()

  texts = [payload["text"] for payload in gate.to(SLACK)]
  assert len(texts) == 1 + channels._WAITING_PER_CHANNEL
  assert not any("more notification" in text for text in texts)
  db.expire_all()
  row = db.get(models.NotificationChannel, channel["id"])
  sent_at = row.last_sent_at
  assert row.last_error is None  # the note is activity, not a failed send
  omission = [item for item in _activity(client, auth, channel) if item["error"] == _OMITTED]
  assert [item["title"] for item in omission] == ["4 notifications not copied"]

  gate.held.clear()
  channels.send_later(_selected(db), _message(99))
  _drain()
  assert gate.to(SLACK)[-1]["text"].startswith("*Notification 99*")
  db.expire_all()
  row = db.get(models.NotificationChannel, channel["id"])
  assert row.last_error is None and row.last_sent_at >= sent_at
  activity = _activity(client, auth, channel)
  assert activity[0]["title"] == "Notification 99" and activity[0]["error"] is None
  assert _OMITTED in [item["error"] for item in activity]


def test_a_sent_count_after_a_filter_change_is_not_marked_failed(client, auth, db, gate):
  channel = _add(client, auth, SLACK, app_ids=[1])
  gate.held.add(SLACK)
  channels.send_later(_selected(db), _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 15):
    channels.send_later(_selected(db), _message(n))
  assert client.patch(
    f"/api/channels/{channel['id']}", headers=auth, json={"app_ids": [1, 2]},
  ).status_code == 200
  # Overflow keeps arriving under the second app choice.
  for n in range(15, 18):
    channels.send_later(_selected(db), _message(n))
  queue = channels._QUEUES[channel["id"]]
  assert (queue.count, queue.count_apps, queue.unattributable) == (3, ("1", "2"), 4)
  gate.release.set()
  _drain()

  texts = [payload["text"] for payload in gate.to(SLACK)]
  assert texts[1].startswith("*3 more notifications are in Möbius*")
  db.expire_all()
  row = db.get(models.NotificationChannel, channel["id"])
  assert row.last_error is None  # the count was delivered
  activity = _activity(client, auth, channel)
  summary = [item for item in activity if item["title"] == "3 more notifications are in Möbius"]
  assert [item["error"] for item in summary] == [None]
  omission = [item for item in activity if item["error"] == _OMITTED]
  assert [item["title"] for item in omission] == ["4 notifications not copied"]


def test_omission_notes_stay_within_the_activity_limit(client, auth, db, gate):
  channel = _add(client, auth, SLACK)
  target = channels.Target.of(db.get(models.NotificationChannel, channel["id"]))
  for _ in range(channels.ACTIVITY_KEPT + 5):
    channels._record_omission(target, 4, _OMITTED)
  assert db.query(models.ChannelDelivery).filter(
    models.ChannelDelivery.channel_id == channel["id"],
  ).count() == channels.ACTIVITY_KEPT


def _seed_activity(channel_id, count):
  with channels.SessionLocal() as session:
    for n in range(count):
      session.add(models.ChannelDelivery(channel_id=channel_id, source="post", title=f"New link {n}"))
    session.commit()


def _activity_ids(db, channel_id):
  db.expire_all()
  return [row_id for (row_id,) in db.query(models.ChannelDelivery.id).filter(
    models.ChannelDelivery.channel_id == channel_id,
  ).order_by(models.ChannelDelivery.id)]


def test_a_link_replaced_just_before_the_omission_insert_gets_no_note(client, auth, db, gate):
  from sqlalchemy import event

  from app.database import engine

  channel = _add(client, auth, SLACK)
  target = channels.Target.of(db.get(models.NotificationChannel, channel["id"]))
  replaced = []

  def replace_link(_conn, _cursor, statement, *_args):
    # Replace the link and give the new one a full history, committed on its
    # own connection right before the note's INSERT runs: after any earlier
    # read of the channel in the recording session.
    if replaced or not statement.lstrip().upper().startswith("INSERT INTO CHANNEL_DELIVERIES"):
      return
    replaced.append(True)
    with channels.SessionLocal() as session:
      row = session.get(models.NotificationChannel, channel["id"])
      row.url_encrypted = channels.encrypt_url(OTHERS[0])
      session.commit()
    _seed_activity(channel["id"], channels.ACTIVITY_KEPT)

  event.listen(engine, "before_cursor_execute", replace_link)
  try:
    channels._record_omission(target, 4, _OMITTED)
  finally:
    event.remove(engine, "before_cursor_execute", replace_link)

  assert replaced
  titles = [item["title"] for item in _activity(client, auth, channel)]
  # The old link's note is not added, and the new link's history is not pruned.
  assert titles == [f"New link {n}" for n in reversed(range(channels.ACTIVITY_KEPT))]


def test_a_stale_outcome_never_prunes_the_replacement_history(client, auth, db, gate):
  channel = _add(client, auth, SLACK)
  target = channels.Target.of(db.get(models.NotificationChannel, channel["id"]))
  assert client.patch(
    f"/api/channels/{channel['id']}", headers=auth, json={"url": OTHERS[0]},
  ).status_code == 200
  _seed_activity(channel["id"], channels.ACTIVITY_KEPT)
  before = _activity_ids(db, channel["id"])

  channels._record_omission(target, 4, _OMITTED)
  channels.record_outcome(target, _message(1), None)
  assert _activity_ids(db, channel["id"]) == before
  db.expire_all()
  assert db.get(models.NotificationChannel, channel["id"]).last_sent_at is None


def test_an_unchanged_link_records_the_note_within_the_limit(client, auth, db, gate):
  channel = _add(client, auth, SLACK, app_ids=[1])
  target = channels.Target.of(db.get(models.NotificationChannel, channel["id"]))
  # Other settings may change; the destination is the same link.
  assert client.patch(
    f"/api/channels/{channel['id']}", headers=auth, json={"app_ids": [1, 2], "label": "Team"},
  ).status_code == 200
  _seed_activity(channel["id"], channels.ACTIVITY_KEPT)
  before = _activity_ids(db, channel["id"])

  channels._record_omission(target, 4, _OMITTED)
  after = _activity_ids(db, channel["id"])
  assert len(after) == channels.ACTIVITY_KEPT
  assert after[:-1] == before[1:]  # only the oldest entry made room
  activity = _activity(client, auth, channel)
  assert (activity[0]["title"], activity[0]["error"]) == ("4 notifications not copied", _OMITTED)


def test_no_count_goes_to_a_channel_that_stopped_copying(client, auth, db, gate):
  channel = _add(client, auth, SLACK)
  gate.held.add(SLACK)
  selected = _selected(db)
  channels.send_later(selected, _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 13):
    channels.send_later(selected, _message(n))
  client.patch(f"/api/channels/{channel['id']}", headers=auth, json={"copy_notifications": False})
  gate.release.set()
  _drain()
  assert len(gate.to(SLACK)) == 1


def test_two_app_choices_are_never_merged_into_one_count():
  queue = channels._ChannelQueue()
  for _ in range(3):
    channels._count_overflow(queue, ("1",))
  for _ in range(2):
    channels._count_overflow(queue, ("1", "2"))
  assert (queue.count, queue.count_apps, queue.unattributable) == (2, ("1", "2"), 3)


def test_a_failed_count_says_how_many_were_not_copied(client, auth, db, gate, monkeypatch):
  channel = _add(client, auth, SLACK)
  gate.held.add(SLACK)
  selected = _selected(db)
  channels.send_later(selected, _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 13):
    channels.send_later(selected, _message(n))
  real = gate.post

  def refuse_counts(url, payload):
    real(url, payload)
    if "more notification" in payload["text"]:
      raise channels._DeliveryError("The service answered 500.")

  monkeypatch.setattr(channels, "_post", refuse_counts)
  gate.release.set()
  _drain()
  activity = client.get(f"/api/channels/{channel['id']}/activity", headers=auth).json()
  errors = [item.get("error") for item in (activity if isinstance(activity, list) else activity["items"])]
  assert "2 notifications weren't copied here. The service answered 500." in errors


def test_a_removed_channels_waiting_copies_go_with_it(client, auth, db, gate):
  channel = _add(client, auth, SLACK)
  gate.held.add(SLACK)
  selected = _selected(db)
  channels.send_later(selected, _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 15):
    channels.send_later(selected, _message(n))
  assert client.delete(f"/api/channels/{channel['id']}", headers=auth).status_code == 204
  # A producer still holding the old selection queues once more after removal.
  channels.send_later(selected, _message(99))
  gate.release.set()
  _drain()
  assert len(gate.to(SLACK)) == 1  # only the send already in flight
  assert channels._QUEUES == {}


def test_the_pool_holds_at_most_one_job_per_channel(client, auth, db, gate):
  _add(client, auth, SLACK)
  gate.held.add(SLACK)
  selected = _selected(db)
  for n in range(200):
    channels.send_later(selected, _message(n))
  assert gate.entered.wait(5)
  assert channels._SENDS._work_queue.qsize() == 0  # its one job is the send in flight
  assert len(channels._QUEUES) == 1


def test_deleted_channel_rollover_bounds_admitted_identities_and_reuses_capacity(
  client, auth, db, gate, monkeypatch,
):
  class DeferredPool:
    def __init__(self):
      self.jobs = []

    def submit(self, fn, *args):
      self.jobs.append((fn, args))

    def run(self):
      while self.jobs:
        fn, args = self.jobs.pop(0)
        fn(*args)

  pool = DeferredPool()
  monkeypatch.setattr(channels, "_SENDS", pool)
  old = []
  for url in [SLACK, *OTHERS]:
    channel = _add(client, auth, url)
    old.append(channels.Selected(channel["id"], None))
    channels.send_later((old[-1],), _message(len(old)))
  assert len(channels._QUEUES) == channels.MAX_CHANNELS
  channels.send_later((old[0],), _message(11))
  assert [item.title for item in channels._QUEUES[old[0].channel_id].waiting] == [
    "Notification 1", "Notification 11",
  ]

  # The database allows replacements while old jobs wait. Neither those new
  # identities nor a producer holding an old selection can expand the pool.
  for selected in old:
    assert client.delete(f"/api/channels/{selected.channel_id}", headers=auth).status_code == 204
  fresh = []
  for url in [SLACK, *OTHERS]:
    channel = _add(client, auth, url)
    fresh.append(channels.Selected(channel["id"], None))
  for n in range(50):
    channels.send_later((old[n % len(old)], fresh[n % len(fresh)]), _message(100 + n))
  assert len(channels._QUEUES) == channels.MAX_CHANNELS
  assert len(pool.jobs) == channels.MAX_CHANNELS
  assert gate.posts == []

  pool.run()  # deleted destinations are checked before any fake service post
  assert channels._QUEUES == {}
  assert gate.posts == []
  for n, selected in enumerate(fresh):
    channels.send_later((selected,), _message(200 + n))
  pool.run()
  assert channels._QUEUES == {}
  assert sum(len(gate.to(url)) for url in [SLACK, *OTHERS]) == channels.MAX_CHANNELS

  # A late stale selection may take a free slot, but never sends to the old
  # destination and releases its slot again; it needs no permanent tombstone.
  channels.send_later((old[0],), _message(300))
  assert len(channels._QUEUES) == 1
  pool.run()
  assert channels._QUEUES == {}
  assert sum(len(gate.to(url)) for url in [SLACK, *OTHERS]) == channels.MAX_CHANNELS


def test_shutdown_refusal_keeps_nothing_and_says_so(client, auth, db, gate, monkeypatch, caplog):
  _add(client, auth, SLACK)
  stopped = ThreadPoolExecutor(max_workers=1)
  stopped.shutdown()
  monkeypatch.setattr(channels, "_SENDS", stopped)
  with caplog.at_level(logging.WARNING, logger=channels.logger.name):
    channels.send_later(_selected(db), _message(0))
  assert channels._QUEUES == {}
  assert "1 copies not sent at shutdown" in caplog.text
  assert gate.posts == []


def test_activity_failures_log_only_the_channel_and_error_type(client, auth, db, gate, monkeypatch, caplog):
  channel = _add(client, auth, SLACK)
  target = channels.Target.of(db.get(models.NotificationChannel, channel["id"]))
  secret_title, secret_note = "Private title 7f3a", "Private note 9c1e"

  def fail(*args, **_kwargs):
    # A database error carries the statement's parameters: the text itself.
    raise RuntimeError(f"insert failed with {args!r}")

  monkeypatch.setattr(channels, "record_outcome", fail)
  monkeypatch.setattr(channels, "_add_activity", fail)
  with caplog.at_level(logging.DEBUG, logger=channels.logger.name):
    channels._record(target, channels.Message(
      title=secret_title, body="Private body 2b8d", url=None,
      notification_id="n1", source_type="app", source_id="1",
    ), None)
    channels._record_omission(target, 4, secret_note)

  messages = [record.getMessage() for record in caplog.records]
  assert messages == [
    f"notification channel {channel['id'][:8]}: outcome not recorded (RuntimeError)",
    f"notification channel {channel['id'][:8]}: omission not recorded (RuntimeError)",
  ]
  assert all(record.exc_info is None and record.exc_text is None for record in caplog.records)
  for secret in (secret_title, secret_note, "Private body 2b8d", SLACK):
    assert secret not in caplog.text


def test_a_count_goes_out_before_the_omission_note_is_written(client, auth, db, gate, monkeypatch):
  channel = _add(client, auth, SLACK, app_ids=[1])
  gate.held.add(SLACK)
  channels.send_later(_selected(db), _message(0))
  assert gate.entered.wait(5)
  for n in range(1, 15):
    channels.send_later(_selected(db), _message(n))
  assert client.patch(
    f"/api/channels/{channel['id']}", headers=auth, json={"app_ids": [1, 2]},
  ).status_code == 200
  for n in range(15, 18):
    channels.send_later(_selected(db), _message(n))
  queue = channels._QUEUES[channel["id"]]
  assert (queue.count, queue.unattributable) == (3, 4)  # a count and an omission in one step

  new_link = "https://hooks.slack.com/services/T999/B999/newsecret"
  events, real_record_omission = [], channels._record_omission

  def replace_link_while_noting(target, count, note):
    # The owner replaces the link while the note is being written.
    events.append("omission")
    assert client.patch(
      f"/api/channels/{channel['id']}", headers=auth, json={"url": new_link},
    ).status_code == 200
    real_record_omission(target, count, note)

  real_post = gate.post

  def post(url, payload):
    real_post(url, payload)
    if url != SLACK or "Notification 0" not in payload["text"]:
      events.append(("post", url, payload["text"].split("*")[1]))

  monkeypatch.setattr(channels, "_record_omission", replace_link_while_noting)
  monkeypatch.setattr(channels, "_post", post)
  gate.release.set()
  _drain()

  assert events[:2] == [("post", SLACK, "3 more notifications are in Möbius"), "omission"]
  # Nothing reaches the old link once it was replaced; the waiting copies follow the new one.
  assert {event[1] for event in events[2:]} == {new_link}
  db.expire_all()
  row = db.get(models.NotificationChannel, channel["id"])
  assert row.last_error is None
  activity = _activity(client, auth, channel)
  # The replacement keeps its own history: the old link's note is not added to it.
  assert _OMITTED not in [item["error"] for item in activity]
