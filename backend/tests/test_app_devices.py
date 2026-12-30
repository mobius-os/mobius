"""An app may use a paired device only through its own reviewed service, and only
one the owner allowed for that app (``permissions.use_devices``)."""

import asyncio

import pytest

from app import app_consent, auth as auth_mod, models
from app.app_capabilities import contract_from_manifest
from app.browser_access import BrowserLineage
from app.chat_writer import create_chat
from app.manifest_contract import ManifestContractError, validate_manifest_contract
from app.routes import connect
from tests.browser_access_fixtures import link_grant

RID = "a" * 16


@pytest.fixture(autouse=True)
def _clear_connect():
  for state in (connect._channels, connect._commands, connect._host_id_by_token_hash):
    state.clear()
  yield
  for state in (connect._channels, connect._commands, connect._host_id_by_token_hash):
    state.clear()


def _contract(**permissions):
  return contract_from_manifest({
    "id": "remote", "name": "Remote", "version": "1.0.0", "description": "x",
    "entry": "index.jsx", "permissions": permissions})


def _app(db, slug, contract):
  row = models.App(
    name="Remote", description="", jsx_source="", compiled_path="", slug=slug,
    source_dir=f"/tmp/mobius-tests/{slug}", token_nonce=f"{slug}-nonce",
    capability_contract=contract)
  db.add(row)
  db.commit()
  return row


def _host(name):
  host = {"id": connect._new_id(), "name": name, "token_sha256": connect._hash(name),
          "created_at": connect._now(), "platform": "Darwin",
          "runner_capabilities": ["parallel", "command_file", "inventory_body"]}
  connect._save_host(host)
  return host["id"]


@pytest.fixture
def remote(client, db, owner_token):
  owner = db.query(models.Owner).first()
  app = _app(db, "remote", _contract(use_devices=True))
  plain = _app(db, "plain", _contract())
  other = _app(db, "other-remote", _contract(use_devices=True))

  manager = _app(db, "manager", _contract(use_devices=True))
  manager.connect_manage = True
  grant, _ = link_grant(db, owner, "laptop")

  db.add(create_chat(id="device-agent-chat", title="chat", messages=[]))
  db.commit()

  def bearer(token):
    return {"Authorization": f"Bearer {token}"}

  def app_token(row, **claims):
    return bearer(auth_mod.create_app_token(
      row.id, owner.username, owner.token_epoch, app_nonce=row.token_nonce, **claims))

  heads = {
    "owner": bearer(owner_token), "frame": app_token(app),
    "service": app_token(app, service="private"),
    "helper": app_token(app, service="private", delegation_id="d1", delegation_chat="c1"),
    "guest": app_token(app, service="private", browser=BrowserLineage(grant.id)),
    "public": app_token(app, service="public"),
    "manager": app_token(manager),
    "plain": app_token(plain, service="private"),
    "other": app_token(other, service="private"),
    "agent": bearer(auth_mod.create_agent_token(
      "device-agent-chat", owner.username, owner.token_epoch, run_id="run-x")),
  }
  mac, server = _host("Mac"), _host("Server")
  path = f"/api/apps/{app.id}/devices"

  class Remote:
    app_id, install_id = app.id, app.install_id

    def devices(self, who="frame"):
      return client.get(path, headers=heads[who])

    def allow(self, who, device=mac):
      return client.post(path, headers=heads[who], json={"device": device})

    def withdraw(self, who, device=mac):
      return client.request("DELETE", path, headers=heads[who], json={"device": device})

    def confirm(self, device=mac, who="owner"):
      ask = {"app_id": app.id, "action": "device", "scope": {}, "body": {"device": device}}
      shown = client.post("/api/owner-grants/preview", json=ask, headers=heads[who])
      if shown.status_code != 200:
        return shown
      return shown if client.post(
        "/api/owner-grants", json={**ask, "digest": shown.json()["digest"]},
        headers=heads[who]).status_code == 200 else None

    def run(self, who, device=mac, **body):
      return client.post(f"/api/connect/hosts/{device}/exec", headers=heads[who],
                         json={"cmd": "true", **body})

    def output(self, who, request_id=RID, device=mac):
      return client.get(f"/api/connect/hosts/{device}/commands/{request_id}/output", headers=heads[who])

    def cancel(self, who, request_id=RID, device=mac):
      return client.post(f"/api/connect/hosts/{device}/commands/{request_id}/cancel", headers=heads[who])

    def revoke(self):
      return client.delete(f"/api/apps/{app.id}/consent", headers=heads["owner"])

    def delete_app(self):
      return client.delete(f"/api/apps/{app.id}", headers=heads["owner"])

    def get(self, target, who="service"):
      return client.get(target, headers=heads[who])

  handle = Remote()
  handle.mac, handle.server = mac, server
  return handle


def _running(host_id, app, request_id=RID):
  command = connect._ActiveCommand(request_id, 60, cmd="true", app=app, state="running",
                                   started_at=connect._now())
  connect._host_commands(host_id)[request_id] = command
  connect._persist_commands(host_id)
  return command


def test_the_permission_is_a_boolean():
  manifest = {"id": "remote", "name": "Remote", "version": "1.0.0", "description": "x",
              "entry": "index.jsx", "permissions": {"use_devices": "yes"}}
  with pytest.raises(ManifestContractError, match="use_devices"):
    validate_manifest_contract(manifest)


def test_the_app_sees_names_and_state_only(remote):
  listed = remote.devices().json()["devices"]
  assert {d["name"]: d["allowed"] for d in listed} == {"Mac": False, "Server": False}
  assert set(listed[0]) == {"device", "name", "platform", "online", "allowed"}
  assert remote.devices("other").status_code == 403


def test_allowing_needs_the_owners_tap_for_that_exact_device(remote):
  assert remote.allow("other", "h_" + "0" * 16).status_code == 403
  refused = remote.allow("frame")
  assert refused.status_code == 403 and refused.json()["detail"]["code"] == "owner_grant_required"
  assert remote.confirm(who="agent").status_code in (401, 403)
  assert remote.allow("agent").status_code in (401, 403)
  sheet = remote.confirm().json()
  assert sheet["headline"] == "Let Remote use Mac"
  assert sheet["facts"][0] == {"label": "Device", "value": "Mac (Darwin)"}
  assert remote.allow("frame", remote.server).status_code == 403
  assert remote.allow("frame").status_code == 200
  assert {d["name"]: d["allowed"] for d in remote.devices().json()["devices"]} == {
    "Mac": True, "Server": False}
  assert remote.allow("frame").status_code == 403


def test_only_the_service_of_the_allowed_app_runs_commands_there(remote):
  assert remote.run("service").json()["detail"]["code"] == "device_not_allowed"
  assert remote.allow("owner").status_code == 200
  # Admitted: the refusal is now about the device being offline.
  assert remote.run("service").status_code == 409
  # An app's job holds the same plain app token as its frame.
  for who in ("frame", "helper", "guest", "public", "plain", "other"):
    assert remote.run(who).status_code == 403, who
  assert remote.run("service", remote.server).status_code == 403


def test_managing_connect_still_covers_every_device(remote):
  assert remote.run("manager").status_code == 409  # offline, not refused


def test_the_permission_opens_nothing_else_in_connect(remote):
  remote.allow("owner")
  for target in ("/api/connect/hosts", f"/api/connect/hosts/{remote.mac}/commands",
                 "/api/connect/outbound"):
    assert remote.get(target).status_code == 403, target


def test_a_service_reaches_only_the_commands_it_started(remote):
  remote.allow("owner")
  mine = _running(remote.mac, remote.install_id)
  theirs = _running(remote.mac, None, "b" * 16)
  assert remote.output("service").status_code == 200
  assert remote.output("service", "b" * 16).status_code == 404
  assert remote.cancel("service", "b" * 16).status_code == 404 and theirs.state == "running"
  assert remote.run("service", request_id="b" * 16, timeout=60).status_code == 409
  assert remote.cancel("service").status_code == 200 and mine.state == "canceling"
  # Ownership holds once finished, and the owner still reads everything.
  for request_id in (RID, "b" * 16):
    connect._finish_command(remote.mac, request_id, {"stdout": "x", "exit_code": 0})
  assert remote.output("service").status_code == 200
  assert remote.output("service", "b" * 16).status_code == 404
  result = remote.output("owner").json()["result"]
  assert result["stdout"] == "x" and "app" not in result


def test_ownership_survives_a_server_restart(remote):
  remote.allow("owner")
  _running(remote.mac, remote.install_id)
  connect._commands.clear()
  assert remote.output("service").status_code == 200


def test_withdrawing_refuses_the_next_command_and_stops_the_running_one(remote):
  remote.allow("owner")
  mine = _running(remote.mac, remote.install_id)
  owners = _running(remote.mac, None, "b" * 16)
  waiting = connect._ActiveCommand("c" * 16, 60, cmd="true", app=remote.install_id)
  connect._host_commands(remote.mac)["c" * 16] = waiting
  withdrawn = remote.withdraw("frame")
  assert withdrawn.status_code == 200, withdrawn.text
  assert mine.state == "canceling" and owners.state == "running"
  assert waiting.result["outcome"] == "canceled"
  assert remote.run("service").status_code == 403


@pytest.mark.asyncio
async def test_a_command_admitted_just_before_a_withdrawal_never_starts(remote):
  remote.allow("owner")
  sender = connect.CommandSender(app=remote.install_id)
  remote.withdraw("frame")
  with pytest.raises(connect.HTTPException) as refused:
    await connect.exec_on_host(remote.mac, connect.ExecBody(cmd="true"), sender=sender)
  assert refused.value.status_code == 403 and not connect._host_commands(remote.mac)


@pytest.mark.asyncio
async def test_the_owners_list_names_the_app_that_ran_a_command(remote):
  remote.allow("owner")
  channel = connect._channels[remote.mac] = connect._Channel()
  sender = connect.CommandSender(app=remote.install_id, app_name="Remote")
  for request_id, said, shown in ((RID, None, "Remote"), ("b" * 16, "Read a file", "Remote: Read a file")):
    task = asyncio.create_task(connect.exec_on_host(remote.mac, connect.ExecBody(
      cmd="true", request_id=request_id, stream=True, description=said), sender=sender))
    await channel.queue.get()
    connect._mark_command_started(remote.mac, request_id)
    await task
    assert connect._find_command(remote.mac, request_id).label == shown
    connect._runner_result(remote.mac, connect.ResultBody(request_id=request_id))
  recent = connect.connect_output.recent(remote.mac)
  assert {item["label"] for item in recent} == {"Remote", "Remote: Read a file"}


def _store_app(db, remote):
  """Make the app a Store app whose owner accepted what it asks for."""
  app = db.get(models.App, remote.app_id)
  app.manifest_url = "https://example.test/remote/mobius.json"
  app.accepted_consent = app_consent.platform_acceptance(app.capability_contract)
  db.commit()
  assert app_consent.status(app) == "accepted"
  return app


def test_taking_back_the_apps_access_stops_its_commands_and_forgets_the_device(remote, db):
  _store_app(db, remote)
  remote.allow("owner")
  mine = _running(remote.mac, remote.install_id)
  owners = _running(remote.mac, None, "b" * 16)
  assert remote.revoke().status_code == 200
  assert mine.state == "canceling" and owners.state == "running"
  # Accepting the app again must not hand it the device back.
  assert not connect.host_allows_app(connect._load_host(remote.mac), remote.install_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("contract", [
  _contract(use_devices=True, github_access=True), _contract(),
], ids=["paused for review", "permission dropped"])
async def test_an_update_that_ends_the_access_stops_commands_but_keeps_the_answer(
    remote, db, contract):
  app = _store_app(db, remote)
  remote.allow("owner")
  mine = _running(remote.mac, remote.install_id)
  owners = _running(remote.mac, None, "b" * 16)
  # Admitted before the update, and about to be registered after it.
  sender = connect.CommandSender(app=remote.install_id)
  app.capability_contract = contract
  db.commit()
  await app_consent.enforce_current_grant(db, app)
  assert mine.state == "canceling" and owners.state == "running"
  with pytest.raises(connect.HTTPException) as refused:
    await connect.exec_on_host(remote.mac, connect.ExecBody(cmd="true"), sender=sender)
  assert refused.value.status_code == 403
  assert connect.host_allows_app(connect._load_host(remote.mac), remote.install_id)


@pytest.mark.asyncio
async def test_an_update_within_the_grant_leaves_commands_running(remote, db):
  app = _store_app(db, remote)
  mine = _running(remote.mac, remote.install_id)
  await app_consent.enforce_current_grant(db, app)
  assert mine.state == "running"


def test_a_stop_that_cannot_be_recorded_does_not_spare_the_others(remote, monkeypatch):
  remote.allow("owner")
  first = connect._ActiveCommand(RID, 60, cmd="true", app=remote.install_id)
  connect._host_commands(remote.mac)[RID] = first
  second = _running(remote.mac, remote.install_id, "b" * 16)
  # No longer allowed there, as after an earlier delete that failed halfway.
  third = _running(remote.server, remote.install_id, "c" * 16)
  sent = []
  monkeypatch.setattr(connect, "_send_to_runner", lambda host, event: sent.append(event["request_id"]))
  finish = connect._finish_command

  def full_disk(host_id, request_id, result):
    if request_id == RID:
      raise OSError("disk full")
    return finish(host_id, request_id, result)

  monkeypatch.setattr(connect, "_finish_command", full_disk)
  assert remote.delete_app().status_code in (200, 204)
  assert second.state == third.state == "canceling"
  assert sorted(sent) == [RID, "b" * 16, "c" * 16]


@pytest.mark.asyncio
async def test_an_unreadable_history_never_blocks_ending_the_access(
    remote, db, monkeypatch):
  app = _store_app(db, remote)
  remote.allow("owner")
  _running(remote.mac, remote.install_id)
  _running(remote.mac, None, "b" * 16)
  sent = []
  monkeypatch.setattr(connect, "_send_to_runner", lambda host, event: sent.append(event))
  connect._commands.clear()  # a server restart: commands are restored through the ledger

  def unreadable(*_):
    raise connect.HTTPException(status_code=503)

  monkeypatch.setattr(connect, "_ledger_read", unreadable)
  plain = db.query(models.App).filter_by(slug="plain").one()
  assert await app_consent.enforce_current_grant(db, plain) is True and not sent
  app.capability_contract = _contract(use_devices=True, github_access=True)
  db.commit()
  jobs = []

  async def stop_jobs(app_id):
    jobs.append(app_id)

  monkeypatch.setattr("app.app_jobs.stop_jobs_with_revoked_credentials", stop_jobs)
  assert await app_consent.enforce_current_grant(db, app) is True
  stop = {"type": "cancel", "request_id": RID}
  assert jobs == [app.id] and sent == [stop]
  assert remote.revoke().status_code == 200
  assert not connect.host_allows_app(connect._load_host(remote.mac), remote.install_id)
  assert remote.delete_app().status_code in (200, 204)
  # Readable again: the stop was saved, so a device that missed it gets it now,
  # and the owner's own command there runs on.
  monkeypatch.setattr(connect, "_ledger_read", lambda read, *args: read(*args))
  sent.clear()
  connect._reconcile_runner(remote.mac, {"active_request_ids": [RID, "b" * 16]})
  assert sent == [stop]
  assert {c.state for c in connect._host_commands(remote.mac).values()} == {"canceling", "running"}


def test_a_waiting_command_whose_stop_could_not_be_recorded_is_not_sent_later(
    remote, monkeypatch):
  waiting = connect._ActiveCommand(RID, 60, cmd="true", app=remote.install_id,
                                   not_after=connect._now() + 60)
  connect._host_commands(remote.mac)[RID] = waiting
  connect._persist_commands(remote.mac)

  def damaged(*_):
    raise connect.sqlite3.DatabaseError("malformed")

  with monkeypatch.context() as broken:
    broken.setattr(connect.connect_output, "finish", damaged)
    assert remote.delete_app().status_code in (200, 204)
  saved = connect._load_host(remote.mac)["active_commands"][0]
  assert saved["state"] == "canceling" and "cmd" not in saved
  sent = []
  monkeypatch.setattr(connect, "_send_to_runner", lambda host, event: sent.append(event))
  connect._reconcile_runner(remote.mac, {})
  assert not sent and not connect._host_commands(remote.mac)


@pytest.mark.parametrize("end", ["withdraw", "revoke"])
def test_an_answer_that_cannot_be_saved_does_not_skip_the_stop(remote, db, monkeypatch, end):
  _store_app(db, remote)
  remote.allow("owner")
  mine = _running(remote.mac, remote.install_id)

  def full_disk(*_):
    raise OSError("disk full")

  monkeypatch.setattr(connect, "_disallow_app", full_disk)
  with pytest.raises(OSError):
    remote.withdraw("owner") if end == "withdraw" else remote.revoke()
  assert mine.state == "canceling"


def test_an_app_without_an_installation_id_stops_nobody_elses_commands(remote):
  owners = _running(remote.mac, None)
  connect.forget_app(None)
  connect.stop_app_commands("")
  assert owners.state == "running"


def test_an_update_that_drops_the_permission_ends_the_access(remote, db):
  remote.allow("owner")
  app = db.get(models.App, remote.app_id)
  app.capability_contract = _contract()
  db.commit()
  assert remote.run("service").status_code == 403
  assert remote.devices().status_code == 422
  # The owner's answer is theirs: declaring the permission again finds it.
  app.capability_contract = _contract(use_devices=True)
  db.commit()
  assert {d["name"]: d["allowed"] for d in remote.devices().json()["devices"]} == {
    "Mac": True, "Server": False}


def test_deleting_the_app_stops_its_commands_and_forgets_the_device(remote):
  remote.allow("owner")
  mine = _running(remote.mac, remote.install_id)
  owners = _running(remote.mac, None, "b" * 16)
  assert remote.delete_app().status_code in (200, 204)
  assert mine.state == "canceling" and owners.state == "running"
  # Restoring the app keeps its installation id, so the record itself must be clear.
  assert not connect.host_allows_app(connect._load_host(remote.mac), remote.install_id)
