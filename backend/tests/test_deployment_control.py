"""Container replacement request and status boundary tests."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app import deployment_control as dc


_TEST_DIGEST = "sha256:" + "d" * 64
_REQUIRED_HELPER_PROTOCOL = dc._required_helper_protocol
_ENSURE_HOST_HELPER = dc._ensure_host_helper_meets_release


@pytest.fixture(autouse=True)
def served_helper_requirement(monkeypatch):
  """Synthetic targets are not commits here, and most tests stub the status
  read for other contracts. The helper-protocol gate tests below opt in."""
  monkeypatch.setattr(dc, "_required_helper_protocol",
                      lambda target_sha=None, repo=None: _REQUIRED_HELPER_PROTOCOL())
  monkeypatch.setattr(dc, "_ensure_host_helper_meets_release", lambda _target: None)


@pytest.fixture
def helper_gate(monkeypatch):
  monkeypatch.setattr(dc, "_ensure_host_helper_meets_release", _ENSURE_HOST_HELPER)


@pytest.fixture(autouse=True)
def bound_operations(monkeypatch):
  """Replacement requests bind their exact operation to the prepared update;
  record those bindings instead of requiring a prepared checkout."""
  calls = []

  def bind(target, operation, *, publish=None, **_kw):
    calls.append(("bind", target, operation))
    if publish is not None:
      try:
        publish()  # the real binding publishes the request under the same lock
      except BaseException:
        calls.append(("unbind", target, operation))  # ...and releases itself
        raise

  monkeypatch.setattr(dc.platform_update, "bind_update_operation", bind)
  monkeypatch.setattr(
    dc.platform_update, "unbind_update_operation",
    lambda target, operation, **_kw: calls.append(("unbind", target, operation)),
  )
  monkeypatch.setattr(dc.platform_update, "frozen_image_sha", lambda: None)
  return calls


def _prepared_record(target="b" * 40):
  return {
    "state": "prepared", "snapshot": "1" * 40, "prepared": "e" * 40,
    "target": target, "image_digest": None, "requires_image": True,
    "late": None, "late_committed": None,
  }


def _install_latest_release(monkeypatch, sha="a" * 40):
  async def latest():
    return {
      "build_sha": sha,
      "image_digest": _TEST_DIGEST,
      "image_ref": f"ghcr.io/mobius-os/mobius:sha-{sha}@{_TEST_DIGEST}",
    }

  monkeypatch.setattr(dc, "latest_official_release", latest)


def _install_source_apply(monkeypatch):
  async def ready():
    return {"supported": True, "state": "idle"}
  async def apply(**plan):
    return _prepared_record()
  monkeypatch.setattr(dc, "read_rebuild_status", ready)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", apply)


def _install_reviewed_image_plan(monkeypatch):
  monkeypatch.setattr(
    dc.platform_update, "reviewed_container_rebuild_plan",
    lambda **plan: {
      **plan, "activation": {"level": "image_rebuild", "required_actions": ["image_rebuild"]},
    },
  )


def _install_control(tmp_path, monkeypatch):
  control = tmp_path / "mobius-rebuild"
  inbox = control / "inbox"
  inbox.mkdir(parents=True)
  (control / "status.json").write_text(json.dumps({
    "state": "idle", "handoff": "external-cutover-v1", "request_versions": [1, 2],
    "helper_protocol": dc._required_helper_protocol(),
  }), encoding="utf-8")
  monkeypatch.setattr(dc, "_control_dir", lambda: control)
  return control, inbox


def _install_managed_cutover_marker(tmp_path, monkeypatch, boot_id="boot-test"):
  run_dir = tmp_path / "run"
  run_dir.mkdir(exist_ok=True)
  (run_dir / "managed-cutover-ready").write_text(
    f"{boot_id}\n", encoding="utf-8",
  )
  monkeypatch.setenv("MOBIUS_BOOT_ID", boot_id)


def test_managed_request_uses_the_private_broker_without_credentials(monkeypatch):
  settings = SimpleNamespace(
    mobius_sso_enabled=True,
  )
  captured = []

  def handle(request):
    captured.append(request)
    return httpx.Response(200, json={})

  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(
    dc, "broker_client",
    lambda **_kwargs: httpx.Client(
      base_url="http://broker", transport=httpx.MockTransport(handle),
    ),
  )

  assert dc._managed_request("GET", "status") == {}
  assert captured[0].url == httpx.URL(
    "http://broker/managed/api/instance/v1/container-replacement/status"
  )
  assert "authorization" not in captured[0].headers


@pytest.mark.parametrize("status", [400, 409])
def test_managed_request_recognizes_only_structured_client_rejections(
  monkeypatch, status,
):
  settings = SimpleNamespace(
    mobius_sso_enabled=True,
  )

  def handle(_request):
    return httpx.Response(
      status, json={"detail": "Replacement handoff rejected."}
    )

  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(
    dc, "broker_client",
    lambda **_kwargs: httpx.Client(
      base_url="http://broker", transport=httpx.MockTransport(handle),
    ),
  )

  with pytest.raises(dc.DeploymentControlError) as exc:
    dc._managed_request("POST", "start", {"operation_id": "replacement"})

  assert exc.value.code == "controller_rejected"
  assert exc.value.status_code == 409


@pytest.mark.parametrize(
  ("status", "body"),
  [
    (409, b"not-json"),
    (502, b'{"detail":"Replacement could not start."}'),
    (503, b'{"detail":"Replacement could not start."}'),
    (504, b'{"detail":"Replacement could not start."}'),
  ],
)
def test_managed_request_keeps_ambiguous_http_failures_ambiguous(
  monkeypatch, status, body,
):
  settings = SimpleNamespace(
    mobius_sso_enabled=True,
  )

  def handle(_request):
    return httpx.Response(status, content=body)

  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(
    dc, "broker_client",
    lambda **_kwargs: httpx.Client(
      base_url="http://broker", transport=httpx.MockTransport(handle),
    ),
  )

  with pytest.raises(dc.DeploymentControlError) as exc:
    dc._managed_request("POST", "start", {"operation_id": "replacement"})

  assert exc.value.code == "controller_unavailable"
  assert exc.value.status_code == 503


@pytest.mark.parametrize("status", [401, 403])
def test_managed_request_reports_account_disconnect_distinctly(monkeypatch, status):
  """A rejected instance credential is a fixable disconnect, not an outage."""
  settings = SimpleNamespace(mobius_sso_enabled=True)

  def handle(_request):
    return httpx.Response(status, content=b'{"detail":"Unauthorized"}')

  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(
    dc, "broker_client",
    lambda **_kwargs: httpx.Client(
      base_url="http://broker", transport=httpx.MockTransport(handle),
    ),
  )

  with pytest.raises(dc.DeploymentControlError) as exc:
    dc._managed_request("GET", "release")

  assert exc.value.code == "account_disconnected"
  assert exc.value.status_code == 409
  assert "Reconnect" in exc.value.message


def test_normalize_rejects_unknown_controller_state():
  with pytest.raises(dc.DeploymentControlError) as exc:
    dc._normalize_status({"state": "doing_magic"})
  assert exc.value.code == "controller_invalid_response"


@pytest.mark.asyncio
async def test_latest_official_release_requires_verified_sha_and_digest(
  monkeypatch,
):
  monkeypatch.setattr(dc, "_managed_request", lambda *_args: {
    "build_sha": "b" * 40,
    "image_digest": "sha256:" + "c" * 64,
    "image_ref": "immutable-ref",
  })

  release = await dc.latest_official_release()

  assert release == {
    "build_sha": "b" * 40,
    "image_digest": "sha256:" + "c" * 64,
    "image_ref": "immutable-ref",
  }

  monkeypatch.setattr(dc, "_managed_request", lambda *_args: {
    "build_sha": "b" * 40,
    "image_digest": "mutable",
  })
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.latest_official_release()
  assert exc.value.code == "controller_invalid_response"


def _release_lookups(monkeypatch, *answers):
  """Stub the account service's release endpoint; each call takes the next
  answer (an exception is raised). Returns the list of calls made."""
  calls = []
  pending = list(answers)

  def managed_request(method, suffix, *_args):
    calls.append((method, suffix))
    answer = pending.pop(0) if len(pending) > 1 else pending[0]
    if isinstance(answer, Exception):
      raise answer
    return answer

  monkeypatch.setattr(dc, "_managed_request", managed_request)
  return calls


def _release(char: str) -> dict:
  return {
    "build_sha": char * 40,
    "image_digest": "sha256:" + char * 64,
    "image_ref": "immutable-" + char,
  }


@pytest.mark.asyncio
async def test_passive_release_reads_reuse_a_recent_verified_lookup(monkeypatch):
  calls = _release_lookups(monkeypatch, _release("a"))

  first = await dc.recent_official_release()
  second = await dc.recent_official_release()

  assert first == second == _release("a")
  assert calls == [("GET", "release")]


@pytest.mark.asyncio
async def test_passive_release_reads_look_up_again_once_the_reuse_window_ends(
  monkeypatch,
):
  calls = _release_lookups(monkeypatch, _release("a"), _release("b"))
  now = [1000.0]
  monkeypatch.setattr(dc.time, "monotonic", lambda: now[0])

  assert (await dc.recent_official_release())["build_sha"] == "a" * 40
  now[0] += dc.RECENT_RELEASE_MAX_AGE_SECONDS - 1
  assert (await dc.recent_official_release())["build_sha"] == "a" * 40
  now[0] += 2
  assert (await dc.recent_official_release())["build_sha"] == "b" * 40
  assert len(calls) == 2


@pytest.mark.asyncio
async def test_explicit_release_lookup_bypasses_and_refreshes_the_recent_release(
  monkeypatch,
):
  calls = _release_lookups(monkeypatch, _release("a"), _release("b"))

  assert (await dc.recent_official_release())["build_sha"] == "a" * 40
  # "Check for updates" and update review always ask the account service.
  assert (await dc.latest_official_release())["build_sha"] == "b" * 40
  # Passive reads then show what the explicit check found.
  assert (await dc.recent_official_release())["build_sha"] == "b" * 40
  assert len(calls) == 2


@pytest.mark.asyncio
async def test_failed_release_lookups_are_not_remembered_as_a_release(monkeypatch):
  unavailable = dc.DeploymentControlError(
    "controller_unavailable", "The Möbius account service is unavailable.",
  )
  invalid = {"build_sha": "a" * 40, "image_digest": "mutable"}
  calls = _release_lookups(monkeypatch, unavailable, invalid, _release("a"))

  with pytest.raises(dc.DeploymentControlError) as first:
    await dc.recent_official_release()
  assert first.value.code == "controller_unavailable"
  with pytest.raises(dc.DeploymentControlError) as second:
    await dc.recent_official_release()
  assert second.value.code == "controller_invalid_response"
  assert (await dc.recent_official_release())["build_sha"] == "a" * 40
  assert len(calls) == 3


@pytest.mark.asyncio
async def test_concurrent_passive_release_reads_share_one_lookup(monkeypatch):
  started = threading.Event()
  release = threading.Event()
  calls = []

  def slow_lookup(method, suffix, *_args):
    calls.append(suffix)
    started.set()
    release.wait(5)
    return _release("a")

  monkeypatch.setattr(dc, "_managed_request", slow_lookup)
  readers = [asyncio.ensure_future(dc.recent_official_release()) for _ in range(3)]
  await asyncio.to_thread(started.wait, 5)
  release.set()
  results = await asyncio.gather(*readers)

  assert [item["build_sha"] for item in results] == ["a" * 40] * 3
  assert calls == ["release"]


@pytest.mark.asyncio
async def test_a_cancelled_reader_does_not_cancel_the_shared_release_lookup(
  monkeypatch,
):
  release = threading.Event()
  calls = []

  def slow_lookup(method, suffix, *_args):
    calls.append(suffix)
    release.wait(5)
    return _release("a")

  monkeypatch.setattr(dc, "_managed_request", slow_lookup)
  abandoned = asyncio.ensure_future(dc.recent_official_release())
  waiting = asyncio.ensure_future(dc.recent_official_release())
  await asyncio.sleep(0)
  abandoned.cancel()
  release.set()

  assert (await waiting)["build_sha"] == "a" * 40
  assert calls == ["release"]


def test_managed_status_preserves_controller_failure_detail():
  status = dc._normalize_managed_status({
    "state": "rolled_back",
    "expected_sha": "a" * 40,
    "message": "Previous deployment restored.",
    "error": "Public URL served the wrong build SHA.",
  })

  assert status["state"] == "rolled_back"
  assert status["error"] == "Public URL served the wrong build SHA."
  assert status["release_source"] == "latest_ghcr"


@pytest.mark.asyncio
async def test_reviewed_rebuild_uses_exact_plan_target_and_digest(monkeypatch):
  _install_source_apply(monkeypatch)
  target = "b" * 40
  digest = "sha256:" + "c" * 64
  captured = {}

  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda: "railway",
  )
  monkeypatch.setattr(
    dc.platform_update,
    "reviewed_container_rebuild_plan",
    lambda **plan: {
      "target_sha": plan["target_sha"],
      "image_digest": plan["image_digest"],
      "local_base_sha": plan["current_sha"],
      "activation": {
        "level": "image_rebuild", "required_actions": ["image_rebuild"], "deployment": "railway",
        "reasons": [], "guidance": [],
      },
    },
  )

  async def start(expected_sha, expected_digest, *, final_check):
    captured.update(sha=expected_sha, digest=expected_digest)
    final_check()
    return {"state": "queued"}

  monkeypatch.setattr(dc, "managed_cutover_ready", lambda: True)
  monkeypatch.setattr(dc, "_request_managed_rebuild", start)

  status = await dc.request_reviewed_rebuild(
    db=None,
    plan_id="a" * 64,
    current_sha="1" * 40,
    target_sha=target,
    image_digest=digest,
  )

  assert status["state"] == "queued"
  assert captured == {"sha": target, "digest": digest}


@pytest.mark.asyncio
async def test_railway_reviewed_rebuild_never_consults_the_host_helper(monkeypatch):
  # The host-helper protocol is a self-hosted contract; a managed deployment
  # has no host status to read and must not be refused for its absence.
  monkeypatch.setattr(dc, "_ensure_host_helper_meets_release",
                      lambda _target: pytest.fail("Railway consulted the host helper gate"))
  await test_reviewed_rebuild_uses_exact_plan_target_and_digest(monkeypatch)


@pytest.mark.asyncio
async def test_reviewed_immutable_plan_does_not_reconsult_moving_ghcr_main(
  monkeypatch,
):
  _install_source_apply(monkeypatch)
  target = "b" * 40
  digest = "sha256:" + "c" * 64
  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda: "railway",
  )

  async def moving_main_must_not_be_read():
    raise AssertionError("immutable review reconsulted the moving main tag")

  monkeypatch.setattr(dc, "latest_official_release", moving_main_must_not_be_read)
  monkeypatch.setattr(
    dc.platform_update,
    "reviewed_container_rebuild_plan",
    lambda **plan: {
      "target_sha": plan["target_sha"],
      "image_digest": plan["image_digest"],
      "local_base_sha": plan["current_sha"],
      "activation": {
        "level": "image_rebuild", "required_actions": ["image_rebuild"], "deployment": "railway",
        "reasons": [], "guidance": [],
      },
    },
  )

  async def start(expected_sha, expected_digest, *, final_check):
    final_check()
    return {
      "state": "queued", "expected_sha": expected_sha,
      "image_digest": expected_digest,
    }

  monkeypatch.setattr(dc, "managed_cutover_ready", lambda: True)
  monkeypatch.setattr(dc, "_request_managed_rebuild", start)

  result = await dc.request_reviewed_rebuild(
    db=None,
    plan_id="a" * 64,
    current_sha="1" * 40,
    target_sha=target,
    image_digest=digest,
  )

  assert result["expected_sha"] == target
  assert result["image_digest"] == digest


@pytest.mark.asyncio
async def test_self_hosted_reviewed_rebuild_applies_then_queues_host_rebuild(
  monkeypatch,
):
  # Self-hosted has no GHCR digest: the reviewed image update applies the source
  # in place (advancing the upstream marker to the target), then queues the host
  # rebuild for the matching sha-<target> image — one confirmation.
  target = "b" * 40
  calls = []
  _install_reviewed_image_plan(monkeypatch)

  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda *a, **k: "self_hosted",
  )

  async def ready_status():
    return {"supported": True, "state": "idle"}

  monkeypatch.setattr(dc, "read_rebuild_status", ready_status)

  async def fake_apply(**plan):
    calls.append(("apply", plan))
    return _prepared_record()

  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", fake_apply)

  async def fake_request_rebuild(*, expected_sha, final_check, image_digest=None):
    final_check()
    assert expected_sha == target
    calls.append(("rebuild", expected_sha))
    return {"state": "queued", "expected_sha": target, "supported": True}

  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", fake_request_rebuild)

  result = await dc.request_reviewed_rebuild(
    db=SimpleNamespace(),
    plan_id="a" * 64,
    current_sha="1" * 40,
    target_sha=target,
    image_digest=None,
  )

  assert result["state"] == "queued"
  assert result["expected_sha"] == target
  # Apply ran with the reviewed plan, then the host rebuild was queued — in order.
  assert [name for name, _ in calls] == ["apply", "rebuild"]
  assert calls[0][1]["target_sha"] == target


@pytest.mark.asyncio
async def test_cancelled_reviewed_rebuild_finishes_after_source_apply_starts(
  monkeypatch,
):
  target = "b" * 40
  _install_reviewed_image_plan(monkeypatch)
  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda: "self_hosted",
  )

  async def ready_status():
    return {"supported": True, "state": "idle"}

  monkeypatch.setattr(dc, "read_rebuild_status", ready_status)
  apply_started = asyncio.Event()
  release_apply = asyncio.Event()
  calls = []

  async def fake_apply(**plan):
    apply_started.set()
    await release_apply.wait()
    calls.append("apply")
    return _prepared_record()

  async def fake_request_rebuild(*, expected_sha, final_check, image_digest=None):
    final_check()
    calls.append("rebuild")
    return {"state": "queued", "expected_sha": expected_sha}

  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", fake_apply)
  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", fake_request_rebuild)
  request = asyncio.create_task(dc.request_reviewed_rebuild(
    db=None,
    plan_id="a" * 64,
    current_sha="1" * 40,
    target_sha=target,
    image_digest=None,
  ))
  await asyncio.wait_for(apply_started.wait(), timeout=2)

  request.cancel()
  await asyncio.sleep(0)
  request.cancel()
  release_apply.set()
  with pytest.raises(asyncio.CancelledError):
    await request

  assert calls == ["apply", "rebuild"]


@pytest.mark.asyncio
async def test_cancelled_reviewed_rebuild_keeps_cancellation_when_apply_fails(
  monkeypatch,
):
  _install_reviewed_image_plan(monkeypatch)
  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda: "self_hosted",
  )

  async def ready_status():
    return {"supported": True, "state": "idle"}

  monkeypatch.setattr(dc, "read_rebuild_status", ready_status)
  apply_started = asyncio.Event()
  release_apply = asyncio.Event()

  async def failing_apply(**_plan):
    apply_started.set()
    await release_apply.wait()
    raise RuntimeError("apply failed after disconnect")

  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", failing_apply)
  request = asyncio.create_task(dc.request_reviewed_rebuild(
    db=None,
    plan_id="a" * 64,
    current_sha="1" * 40,
    target_sha="b" * 40,
    image_digest=None,
  ))
  await asyncio.wait_for(apply_started.wait(), timeout=2)

  request.cancel()
  await asyncio.sleep(0)
  request.cancel()
  release_apply.set()
  with pytest.raises(asyncio.CancelledError):
    await request


_IDLE_HOST = {"supported": True, "state": "idle"}
_UNCONFIGURED_HOST = {
  "supported": False,
  "code": "not_configured",
  "message": "Finish the one-time host setup.",
}
_BUSY_HOST = {"supported": True, "state": "replacing"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("host_status", "apply_state", "expected_error"),
  [
    # A blocked apply returns its own outcome so the review sheet renders it.
    (_IDLE_HOST, "conflict", None),
    (_IDLE_HOST, "rolled_back", None),
    # Host readiness is checked BEFORE any source is applied, so an unready host
    # never leaves a half-applied update behind.
    (_UNCONFIGURED_HOST, None, "not_configured"),
    (_BUSY_HOST, None, "already_running"),
  ],
)
async def test_self_hosted_reviewed_rebuild_never_queues_a_blocked_update(
  monkeypatch, host_status, apply_state, expected_error,
):
  _install_reviewed_image_plan(monkeypatch)
  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda *a, **k: "self_hosted",
  )

  async def status():
    return host_status

  async def fake_apply(**plan):
    if apply_state is None:
      raise AssertionError("source was applied before verifying host readiness")
    return {"state": apply_state, "chat_id": "chat-1"}

  async def must_not_rebuild(**_kwargs):
    raise AssertionError("a blocked update must not queue a rebuild")

  monkeypatch.setattr(dc, "read_rebuild_status", status)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", fake_apply)
  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", must_not_rebuild)
  plan = dict(
    db=SimpleNamespace(), plan_id="a" * 64, current_sha="1" * 40,
    target_sha="b" * 40, image_digest=None,
  )

  if expected_error:
    with pytest.raises(dc.DeploymentControlError) as excinfo:
      await dc.request_reviewed_rebuild(**plan)
    assert excinfo.value.code == expected_error
  else:
    assert (await dc.request_reviewed_rebuild(**plan))["state"] == apply_state


@pytest.mark.asyncio
async def test_managed_prepare_rejects_mismatched_release_echo(
  tmp_path, monkeypatch,
):
  _install_managed_cutover_marker(tmp_path, monkeypatch)
  monkeypatch.setattr(
    dc,
    "get_settings",
    lambda: type("S", (), {"data_dir": str(tmp_path)})(),
  )

  def managed_request(_method, suffix, _payload=None):
    assert suffix == "prepare"
    return {
      "state": "awaiting_handoff",
      "operation_id": "replace_12345678",
      "handoff_nonce": "nonce-secret",
      "expected_sha": "a" * 40,
      "image_digest": "sha256:" + "e" * 64,
    }

  monkeypatch.setattr(dc, "_managed_request", managed_request)

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)

  assert exc.value.code == "controller_invalid_response"


@pytest.mark.asyncio
async def test_managed_start_rejects_mismatched_release_echo(
  tmp_path, monkeypatch,
):
  from app import restart_ledger, restart_util

  _install_managed_cutover_marker(tmp_path, monkeypatch)
  monkeypatch.setattr(
    dc,
    "get_settings",
    lambda: type("S", (), {"data_dir": str(tmp_path)})(),
  )

  def managed_request(_method, suffix, _payload=None):
    if suffix == "prepare":
      return {
        "state": "awaiting_handoff",
        "operation_id": "replace_12345678",
        "handoff_nonce": "nonce-secret",
        "expected_sha": "a" * 40,
        "image_digest": _TEST_DIGEST,
      }
    return {
      "state": "queued",
      "operation_id": "replace_12345678",
      "expected_sha": "b" * 40,
      "image_digest": _TEST_DIGEST,
    }

  monkeypatch.setattr(dc, "_managed_request", managed_request)
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(restart_ledger, "request_managed_cutover", lambda **_kw: None)
  monkeypatch.setattr(restart_ledger, "authorized_cutover_challenge", lambda _id: True)
  monkeypatch.setattr(restart_ledger, "accepted_cutover_receipt", lambda _id: True)
  monkeypatch.setattr(
    restart_util,
    "prepare_managed_container_cutover",
    lambda _id: asyncio.sleep(0),
  )

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)

  assert exc.value.code == "controller_invalid_response"


@pytest.mark.asyncio
async def test_managed_final_validation_runs_before_the_handoff_swaps_source(
  tmp_path, monkeypatch,
):
  from app import restart_ledger, restart_util

  _install_managed_cutover_marker(tmp_path, monkeypatch)
  monkeypatch.setattr(
    dc,
    "get_settings",
    lambda: type("S", (), {"data_dir": str(tmp_path)})(),
  )
  events = []

  def managed_request(_method, suffix, _payload=None):
    events.append(suffix)
    if suffix == "prepare":
      return {
        "state": "awaiting_handoff",
        "operation_id": "replace_12345678",
        "handoff_nonce": "nonce-secret",
        "expected_sha": "a" * 40,
        "image_digest": _TEST_DIGEST,
      }
    return {
      "state": "queued",
      "operation_id": "replace_12345678",
      "expected_sha": "a" * 40,
      "image_digest": _TEST_DIGEST,
    }

  async def drain(_operation_id):
    events.append("drain")

  def final_check():
    events.append("final_check")

  monkeypatch.setattr(dc, "_managed_request", managed_request)
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(restart_ledger, "request_managed_cutover", lambda **_kw: None)
  monkeypatch.setattr(restart_ledger, "authorized_cutover_challenge", lambda _id: True)
  monkeypatch.setattr(restart_ledger, "accepted_cutover_receipt", lambda _id: True)
  monkeypatch.setattr(restart_util, "prepare_managed_container_cutover", drain)

  result = await dc._request_managed_rebuild(
    "a" * 40,
    _TEST_DIGEST,
    final_check=final_check,
  )

  assert result["state"] == "queued"
  # The drain swaps the prepared update into the live checkout, so a review of
  # the live checkout after it would always read as stale.
  assert events == ["final_check", "prepare", "drain", "start"]


@pytest.mark.asyncio
async def test_railway_without_current_handoff_requires_image_upgrade(tmp_path, monkeypatch):
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "get_settings", lambda: type("S", (), {"data_dir": str(tmp_path)})())
  monkeypatch.setattr(dc, "_managed_request", lambda *_args, **_kwargs: pytest.fail(
    "retired bootstrap protocol must not contact the account service"
  ))

  status = await dc.read_rebuild_status()

  assert status["supported"] is False
  assert status["code"] == "controller_upgrade_required"


@pytest.mark.asyncio
async def test_stale_managed_marker_cannot_impersonate_current_boot(
  tmp_path, monkeypatch,
):
  _install_managed_cutover_marker(tmp_path, monkeypatch, boot_id="previous-boot")
  monkeypatch.setenv("MOBIUS_BOOT_ID", "current-boot")
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(
    dc, "get_settings", lambda: type("S", (), {"data_dir": str(tmp_path)})(),
  )
  monkeypatch.setattr(
    dc, "_managed_request", lambda method, suffix: {
      "mode": "handoff", "state": "idle",
    },
  )

  status = await dc.read_rebuild_status()

  assert dc.managed_cutover_ready() is False
  assert status["supported"] is False
  assert status["code"] == "controller_upgrade_required"


def test_managed_marker_belongs_only_to_matching_boot(tmp_path, monkeypatch):
  _install_managed_cutover_marker(tmp_path, monkeypatch, boot_id="current-boot")
  monkeypatch.setattr(
    dc, "get_settings", lambda: type("S", (), {"data_dir": str(tmp_path)})(),
  )

  assert dc.managed_cutover_ready() is True


@pytest.mark.asyncio
async def test_railway_status_uses_account_service(tmp_path, monkeypatch):
  _install_managed_cutover_marker(tmp_path, monkeypatch)
  settings = type("S", (), {"data_dir": str(tmp_path)})()
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(dc, "_managed_request", lambda method, suffix: {
    "operation_id": "replace_123", "state": "deploying",
    "expected_sha": "a" * 40, "message": "Railway is replacing the container.",
  })

  status = await dc.read_rebuild_status()

  assert status["supported"] is True
  assert status["deployment"] == "railway"
  assert status["state"] == "replacing"
  assert status["expected_sha"] == "a" * 40


@pytest.mark.asyncio
async def test_abandoned_railway_handoff_reads_idle_so_the_update_can_retry(
  tmp_path, monkeypatch,
):
  """A handoff whose start never came can never advance: it is not running."""
  from app import restart_ledger, restart_util

  _install_managed_cutover_marker(tmp_path, monkeypatch)
  settings = type("S", (), {"data_dir": str(tmp_path)})()
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(dc, "_managed_handoff", None)
  waiting = {
    "operation_id": "replace_12345678", "state": "awaiting_handoff",
    "expected_sha": "a" * 40, "image_digest": _TEST_DIGEST,
  }

  def managed_request(method, suffix, payload=None):
    if suffix == "prepare":
      return {**waiting, "handoff_nonce": "nonce-secret"}
    assert suffix == "status", "an abandoned handoff must never start"
    return waiting

  seen_during_handoff = []

  async def drain(_operation_id):
    seen_during_handoff.append((await dc.read_rebuild_status())["state"])
    raise RuntimeError("the Host did not authorize this cutover")

  restarts = []

  async def restart():
    restarts.append(True)

  monkeypatch.setattr(dc, "_managed_request", managed_request)
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(restart_ledger, "request_managed_cutover", lambda **_kw: None)
  monkeypatch.setattr(restart_ledger, "authorized_cutover_challenge", lambda _id: True)
  monkeypatch.setattr(restart_ledger, "accepted_cutover_receipt", lambda _id: True)
  monkeypatch.setattr(restart_util, "prepare_managed_container_cutover", drain)
  monkeypatch.setattr(restart_util, "restart_this_worker", restart)

  with pytest.raises(dc.DeploymentControlError):
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)
  await asyncio.sleep(0)

  assert seen_during_handoff == ["preparing"]
  assert restarts == []  # the drain never completed, so nothing to recover
  status = await dc.read_rebuild_status()
  assert status["state"] == "idle"
  assert "stopped before replacing" in status["message"]
  dc._ensure_can_rebuild(status)  # a retry is not refused as already running


@pytest.mark.asyncio
async def test_reviewed_rebuild_selects_managed_handoff_and_checks_source_off_event_loop(tmp_path, monkeypatch):
  from app import restart_ledger, restart_util

  _install_managed_cutover_marker(tmp_path, monkeypatch)
  settings = type("S", (), {"data_dir": str(tmp_path)})()
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  _install_source_apply(monkeypatch)
  request_thread = threading.get_ident()
  review_threads = []

  def review(*_args, **_kwargs):
    review_threads.append(threading.get_ident())
    return {"activation": {"level": "image_rebuild", "required_actions": ["image_rebuild"]}}

  monkeypatch.setattr(
    dc.platform_update, "reviewed_container_rebuild_plan", review,
  )
  calls = []

  def managed_request(method, suffix, payload=None):
    calls.append((method, suffix, payload))
    if suffix == "prepare":
      return {
        "operation_id": "replace_12345678", "handoff_nonce": "nonce-secret",
        "state": "awaiting_handoff", "expected_sha": "a" * 40,
        "image_digest": _TEST_DIGEST,
      }
    return {
      "operation_id": "replace_12345678", "state": "queued",
      "expected_sha": "a" * 40, "image_digest": _TEST_DIGEST,
      "message": "Replacement queued.",
    }

  async def prepare(cutover_id):
    assert cutover_id == "replace_12345678"
    return {"status": "prepared"}

  monkeypatch.setattr(dc, "_managed_request", managed_request)
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(restart_ledger, "request_managed_cutover", lambda **_kw: None)
  monkeypatch.setattr(restart_ledger, "authorized_cutover_challenge", lambda _id: True)
  monkeypatch.setattr(restart_ledger, "accepted_cutover_receipt", lambda _id: True)
  monkeypatch.setattr(restart_util, "prepare_managed_container_cutover", prepare)

  status = await dc.request_reviewed_rebuild(
    db=None, plan_id="b" * 64, current_sha="1" * 40,
    target_sha="a" * 40, image_digest=_TEST_DIGEST,
  )

  assert status["deployment"] == "railway"
  assert status["state"] == "queued"
  # Once before preparing and once as the final check before the handoff.
  assert len(review_threads) == 2
  assert all(thread_id != request_thread for thread_id in review_threads)
  assert calls == [
    ("POST", "prepare", {
      "expected_sha": "a" * 40, "expected_digest": _TEST_DIGEST,
    }),
    ("POST", "start", {
      "operation_id": "replace_12345678", "handoff_nonce": "nonce-secret",
    }),
  ]


@pytest.mark.asyncio
@pytest.mark.parametrize("channel, asked", [("stable", True), ("main", False)])
async def test_a_hosted_stable_release_is_proved_again_before_the_server_drains(
  tmp_path, monkeypatch, channel, asked,
):
  from app import restart_ledger

  _install_managed_cutover_marker(tmp_path, monkeypatch)
  settings = type("S", (), {"data_dir": str(tmp_path)})()
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc.platform_update, "followed_channel", lambda: channel)
  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(dc, "_managed_request", lambda *_a: {
    "operation_id": "replace_12345678", "handoff_nonce": "nonce-secret",
    "state": "awaiting_handoff", "expected_sha": "a" * 40,
    "image_digest": _TEST_DIGEST,
  })
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(
    restart_ledger, "request_managed_cutover",
    lambda **_kw: pytest.fail("a withdrawn release must not start a cutover"),
  )
  admitted = {}

  def withdrawn(_target, _operation, *, require_followed_release, image_digest, **_kw):
    admitted.update(followed=require_followed_release, digest=image_digest)
    raise dc.platform_update.PlatformUpdateError("update_plan_stale")

  monkeypatch.setattr(dc.platform_update, "bind_update_operation", withdrawn)

  with pytest.raises(dc.DeploymentControlError) as refused:
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)

  assert refused.value.code == "update_plan_stale"
  assert admitted == {"followed": asked, "digest": _TEST_DIGEST}


@pytest.mark.asyncio
@pytest.mark.parametrize(
  ("error_code", "restart_count", "reconcile_count"),
  [("controller_rejected", 1, 0), ("controller_unavailable", 0, 1),
   ("controller_invalid_response", 0, 1)],
)
async def test_managed_start_failure_restarts_only_after_definitive_rejection(
  tmp_path, monkeypatch, error_code, restart_count, reconcile_count,
):
  from app import restart_ledger, restart_util

  _install_control(tmp_path, monkeypatch)
  _install_managed_cutover_marker(tmp_path, monkeypatch)
  settings = type("S", (), {"data_dir": str(tmp_path)})()
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "get_settings", lambda: settings)
  monkeypatch.setattr(dc, "_managed_handoff", None)

  def managed_request(method, suffix, payload=None):
    if suffix == "prepare":
      return {
        "state": "prepared",
        "operation_id": "replace_12345678",
        "handoff_nonce": "nonce-secret",
        "expected_sha": "a" * 40,
        "image_digest": _TEST_DIGEST,
      }
    raise dc.DeploymentControlError(error_code, "start failed")

  restarts = []
  reconciliations = []

  async def restart():
    restarts.append(True)

  monkeypatch.setattr(dc, "_managed_request", managed_request)
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(restart_ledger, "request_managed_cutover", lambda **_kw: None)
  monkeypatch.setattr(restart_ledger, "authorized_cutover_challenge", lambda _id: True)
  monkeypatch.setattr(restart_ledger, "accepted_cutover_receipt", lambda _id: True)
  monkeypatch.setattr(restart_util, "prepare_managed_container_cutover", lambda _id: asyncio.sleep(0))
  monkeypatch.setattr(restart_util, "restart_this_worker", restart)
  monkeypatch.setattr(
    dc,
    "_schedule_ambiguous_start_reconciliation",
    lambda operation_id, nonce, _restart: reconciliations.append(
      (operation_id, nonce),
    ),
  )

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)
  await asyncio.sleep(0)

  assert exc.value.code == error_code
  assert len(restarts) == restart_count
  assert len(reconciliations) == reconcile_count
  # Only the reconciliation, which still holds the nonce, keeps the handoff.
  assert dc._managed_handoff == ("replace_12345678" if reconcile_count else None)
  if reconcile_count:
    assert reconciliations == [("replace_12345678", "nonce-secret")]


@pytest.mark.asyncio
async def test_ambiguous_start_recovers_only_after_atomic_cancel_wins(
  monkeypatch,
):
  requests = []

  def managed_request(method, suffix, payload=None):
    requests.append((method, suffix, payload))
    return {
      "operation_id": "replace_12345678",
      "state": "failed",
      "cancelled": True,
    }

  monkeypatch.setattr(
    dc,
    "_managed_request",
    managed_request,
  )
  async def no_sleep(_seconds):
    return None

  monkeypatch.setattr(dc.asyncio, "sleep", no_sleep)
  monkeypatch.setattr(dc, "_managed_handoff", "replace_12345678")
  restarts = []

  async def restart():
    restarts.append(True)

  dc._schedule_ambiguous_start_reconciliation(
    "replace_12345678", "nonce-secret", restart,
  )
  await asyncio.gather(*dc._managed_recovery_tasks)

  assert restarts == [True]
  assert dc._managed_handoff is None  # settled: nothing can start it now
  assert requests == [(
    "POST",
    "cancel",
    {
      "operation_id": "replace_12345678",
      "handoff_nonce": "nonce-secret",
    },
  )]


@pytest.mark.asyncio
async def test_ambiguous_start_leaves_accepted_operation_to_account(
  monkeypatch,
):
  monkeypatch.setattr(
    dc,
    "_managed_request",
    lambda method, suffix, payload=None: {
      "operation_id": "replace_12345678", "state": "queued",
      "cancelled": False,
    },
  )
  async def no_sleep(_seconds):
    return None

  monkeypatch.setattr(dc.asyncio, "sleep", no_sleep)
  restarts = []

  async def restart():
    restarts.append(True)

  await dc._reconcile_ambiguous_managed_start(
    "replace_12345678", "nonce-secret", restart,
  )

  assert restarts == []


@pytest.mark.asyncio
async def test_ambiguous_start_retries_stale_or_malformed_cancel_responses(
  monkeypatch,
):
  responses = iter([
    {"operation_id": "replace_stale", "cancelled": True},
    {"operation_id": "replace_12345678", "state": "failed"},
    {"operation_id": "replace_12345678", "cancelled": True},
  ])
  requests = []

  def managed_request(method, suffix, payload=None):
    requests.append((method, suffix, payload))
    return next(responses)

  monkeypatch.setattr(dc, "_managed_request", managed_request)

  async def no_sleep(_seconds):
    return None

  monkeypatch.setattr(dc.asyncio, "sleep", no_sleep)
  restarts = []

  async def restart():
    restarts.append(True)

  await dc._reconcile_ambiguous_managed_start(
    "replace_12345678", "nonce-secret", restart,
  )

  assert len(requests) == 3
  assert restarts == [True]


@pytest.mark.asyncio
async def test_pre_start_receipt_timeout_recovers_the_drained_worker(
  tmp_path, monkeypatch,
):
  from app import restart_ledger, restart_util

  _install_control(tmp_path, monkeypatch)
  _install_managed_cutover_marker(tmp_path, monkeypatch)
  settings = type("S", (), {"data_dir": str(tmp_path)})()
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "get_settings", lambda: settings)

  requests = []

  def managed_request(method, suffix, payload=None):
    requests.append((method, suffix, payload))
    return {
      "state": "awaiting_handoff",
      "operation_id": "replace_12345678",
      "handoff_nonce": "nonce-secret",
      "expected_sha": "a" * 40,
      "image_digest": _TEST_DIGEST,
    }

  restarts = []

  async def restart():
    restarts.append(True)

  times = iter((0, 0, 16))
  monkeypatch.setattr(
    dc, "time", SimpleNamespace(monotonic=lambda: next(times)),
  )
  monkeypatch.setattr(dc, "_managed_request", managed_request)
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(restart_ledger, "request_managed_cutover", lambda **_kw: None)
  monkeypatch.setattr(restart_ledger, "authorized_cutover_challenge", lambda _id: True)
  monkeypatch.setattr(restart_ledger, "accepted_cutover_receipt", lambda _id: False)
  monkeypatch.setattr(
    restart_util, "prepare_managed_container_cutover", lambda _id: asyncio.sleep(0),
  )
  monkeypatch.setattr(restart_util, "restart_this_worker", restart)

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)
  await asyncio.sleep(0)

  assert exc.value.code == "controller_unavailable"
  assert requests == [(
    "POST", "prepare", {
      "expected_sha": "a" * 40, "expected_digest": _TEST_DIGEST,
    },
  )]
  assert restarts == [True]


@pytest.mark.asyncio
async def test_definitive_rejection_owns_recovery_until_restart_settles(
  tmp_path, monkeypatch,
):
  from app import restart_ledger, restart_util

  _install_control(tmp_path, monkeypatch)
  _install_managed_cutover_marker(tmp_path, monkeypatch)
  settings = type("S", (), {"data_dir": str(tmp_path)})()
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "get_settings", lambda: settings)

  def managed_request(method, suffix, _payload=None):
    if suffix == "prepare":
      return {
        "state": "awaiting_handoff",
        "operation_id": "replace_12345678",
        "handoff_nonce": "nonce-secret",
        "expected_sha": "a" * 40,
        "image_digest": _TEST_DIGEST,
      }
    raise dc.DeploymentControlError("controller_rejected", "rejected")

  started = asyncio.Event()
  release = asyncio.Event()

  async def restart():
    started.set()
    await release.wait()

  owned = set()
  monkeypatch.setattr(dc, "_managed_recovery_tasks", owned)
  monkeypatch.setattr(dc, "_managed_request", managed_request)
  monkeypatch.setattr(restart_ledger, "current_boot_id", lambda: "boot-12345678")
  monkeypatch.setattr(restart_ledger, "request_managed_cutover", lambda **_kw: None)
  monkeypatch.setattr(restart_ledger, "authorized_cutover_challenge", lambda _id: True)
  monkeypatch.setattr(restart_ledger, "accepted_cutover_receipt", lambda _id: True)
  monkeypatch.setattr(
    restart_util, "prepare_managed_container_cutover", lambda _id: asyncio.sleep(0),
  )
  monkeypatch.setattr(restart_util, "restart_this_worker", restart)

  with pytest.raises(dc.DeploymentControlError, match="rejected"):
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)
  await started.wait()

  assert len(owned) == 1
  task = next(iter(owned))
  assert not task.done()

  release.set()
  await task
  await asyncio.sleep(0)
  assert owned == set()


@pytest.mark.asyncio
async def test_self_hosted_dispatch_writes_only_the_reviewed_sha(
  tmp_path, monkeypatch, bound_operations,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  checks = []
  request_thread = threading.get_ident()

  def final_check():
    checks.append(threading.get_ident())
    assert not (inbox / "request.json").exists()

  status = await dc._request_self_hosted_rebuild(
    expected_sha="c" * 40, final_check=final_check,
  )

  assert len(checks) == 1
  assert checks[0] != request_thread

  assert status["state"] == "queued"
  request = json.loads((inbox / "request.json").read_text())
  # The request carries the nonce bound to the prepared update first.
  assert request == {
    "version": 2, "expected_sha": "c" * 40, "nonce": status["request_nonce"],
  }
  assert bound_operations == [
    ("bind", "c" * 40, {"controller": "host", "id": request["nonce"]}),
  ]


@pytest.mark.asyncio
async def test_a_pinned_dispatch_asks_the_helper_to_pull_the_proven_digest(
  tmp_path, monkeypatch, bound_operations,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  status = json.loads((control / "status.json").read_text())
  (control / "status.json").write_text(json.dumps({**status, "request_versions": [1, 2, 3]}))
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  digest = "sha256:" + "d" * 64

  queued = await dc._request_self_hosted_rebuild(
    expected_sha="c" * 40, final_check=lambda: None, image_digest=digest,
  )

  assert json.loads((inbox / "request.json").read_text()) == {
    "version": 3, "expected_sha": "c" * 40, "nonce": queued["request_nonce"],
    "image_digest": digest,
  }


@pytest.mark.asyncio
async def test_a_pinned_dispatch_is_refused_by_a_helper_that_cannot_read_it(
  tmp_path, monkeypatch, bound_operations,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)  # accepts versions 1 and 2
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  with pytest.raises(dc.DeploymentControlError) as refused:
    await dc._request_self_hosted_rebuild(
      expected_sha="c" * 40, final_check=lambda: None, image_digest="sha256:" + "d" * 64,
    )

  assert refused.value.code == "controller_upgrade_required"
  assert not (inbox / "request.json").exists()
  assert bound_operations == []


@pytest.mark.asyncio
@pytest.mark.parametrize("proven, posted, accepted", [
  ("sha256:" + "d" * 64, "sha256:" + "d" * 64, True),   # Stable, the image it proved
  ("sha256:" + "d" * 64, None, False),                  # Stable, a plan without it
  ("sha256:" + "d" * 64, "sha256:" + "e" * 64, False),  # Stable, another image
  (None, "sha256:" + "e" * 64, False),                  # Main has none to name
  (None, None, True),
])
async def test_a_self_hosted_rebuild_installs_the_image_its_release_proved(
  monkeypatch, proven, posted, accepted,
):
  target = "b" * 40
  _install_reviewed_image_plan(monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(dc.platform_update, "release_image_digest", lambda sha, *a: proven)
  sent = []

  async def ready_status():
    return {"supported": True, "state": "idle"}

  async def prepared(**plan):
    return _prepared_record()

  async def queue(*, expected_sha, final_check, image_digest=None):
    sent.append(image_digest)
    return {"state": "queued", "expected_sha": expected_sha, "supported": True}

  monkeypatch.setattr(dc, "read_rebuild_status", ready_status)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", prepared)
  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", queue)
  monkeypatch.setattr(dc, "_ensure_host_helper_meets_release", lambda *_a: None)
  monkeypatch.setattr(dc, "_ensure_host_helper_pins_images", lambda: None)

  request = dc.request_reviewed_rebuild(
    db=SimpleNamespace(), plan_id="a" * 64, current_sha="1" * 40,
    target_sha=target, image_digest=posted,
  )
  if accepted:
    assert (await request)["state"] == "queued"
    assert sent == [posted]
  else:
    with pytest.raises(dc.DeploymentControlError) as refused:
      await request
    assert refused.value.code == "update_plan_invalid"
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("proven, accepted", [
  ("sha256:" + "d" * 64, True), ("sha256:" + "e" * 64, False), (None, False),
])
async def test_a_hosted_rebuild_on_stable_installs_only_the_image_its_release_proved(
  monkeypatch, proven, accepted,
):
  posted = "sha256:" + "d" * 64
  _install_reviewed_image_plan(monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc.platform_update, "followed_channel", lambda: "stable")
  monkeypatch.setattr(dc.platform_update, "release_image_digest", lambda sha, *a: proven)
  sent = []

  async def ready_status():
    return {"supported": True, "state": "idle"}

  async def prepared(**plan):
    return _prepared_record()

  async def start(expected_sha, expected_digest, *, final_check):
    sent.append((expected_sha, expected_digest))
    return {"state": "queued"}

  monkeypatch.setattr(dc, "read_rebuild_status", ready_status)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", prepared)
  monkeypatch.setattr(dc, "_request_managed_rebuild", start)

  request = dc.request_reviewed_rebuild(
    db=SimpleNamespace(), plan_id="a" * 64, current_sha="1" * 40,
    target_sha="b" * 40, image_digest=posted,
  )
  if accepted:
    assert (await request)["state"] == "queued"
    assert sent == [("b" * 40, posted)]
  else:
    with pytest.raises(dc.DeploymentControlError) as refused:
      await request
    assert refused.value.code == "update_plan_invalid"
    assert sent == []


@pytest.mark.asyncio
async def test_admission_that_no_longer_follows_the_release_writes_no_request(
  tmp_path, monkeypatch,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  status = json.loads((control / "status.json").read_text())
  (control / "status.json").write_text(json.dumps({**status, "request_versions": [1, 2, 3]}))
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  admitted = {}

  def withdrawn(
    target, operation, *, publish=None, require_followed_release=False,
    image_digest=None, **_kw,
  ):
    admitted.update(followed=require_followed_release, digest=image_digest)
    raise dc.platform_update.PlatformUpdateError("update_plan_stale")

  monkeypatch.setattr(dc.platform_update, "bind_update_operation", withdrawn)

  with pytest.raises(dc.DeploymentControlError) as refused:
    await dc._request_self_hosted_rebuild(
      expected_sha="c" * 40, final_check=lambda: None, image_digest="sha256:" + "d" * 64,
    )

  assert refused.value.code == "update_plan_stale"
  # The host path always asks, and names the exact digest its request carries.
  assert admitted == {"followed": True, "digest": "sha256:" + "d" * 64}
  assert not (inbox / "request.json").exists()


@pytest.mark.asyncio
async def test_a_helper_that_cannot_read_a_pinned_request_is_refused_before_preparing(
  tmp_path, monkeypatch,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)  # accepts versions 1 and 2
  digest = "sha256:" + "d" * 64
  _install_reviewed_image_plan(monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(dc.platform_update, "release_image_digest", lambda sha, *a: digest)

  async def ready_status():
    return {"supported": True, "state": "idle"}

  async def prepare(**_plan):
    pytest.fail("a prepared update would block a channel switch with nothing able to finish it")

  monkeypatch.setattr(dc, "read_rebuild_status", ready_status)
  monkeypatch.setattr(dc, "_ensure_host_helper_meets_release", lambda *_a: None)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", prepare)

  with pytest.raises(dc.DeploymentControlError) as refused:
    await dc.request_reviewed_rebuild(
      db=SimpleNamespace(), plan_id="a" * 64, current_sha="1" * 40,
      target_sha="b" * 40, image_digest=digest,
    )

  assert refused.value.code == "controller_upgrade_required"
  assert not (inbox / "request.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("proven, echoed, accepted", [
  ("sha256:" + "d" * 64, None, True),                   # a scheduler that echoes no digest
  ("sha256:" + "d" * 64, "sha256:" + "e" * 64, True),   # an echo never overrides the record
  (None, "sha256:" + "d" * 64, False),                  # the release was withdrawn
  ("sha256:" + "e" * 64, "sha256:" + "d" * 64, False),  # the release's image was replaced
])
async def test_an_already_prepared_release_finishes_as_the_image_it_was_prepared_for(
  monkeypatch, proven, echoed, accepted,
):
  target, prepared_for = "b" * 40, "sha256:" + "d" * 64
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(dc.platform_update, "release_image_digest", lambda sha, *a: proven)
  monkeypatch.setattr(
    dc.platform_update, "read_prepared_update",
    lambda: {**_prepared_record(target), "image_digest": prepared_for},
  )
  monkeypatch.setattr(dc.platform_update, "frozen_image_sha", lambda: "0" * 40)
  sent = []

  async def queue(*, expected_sha, final_check, image_digest=None):
    sent.append(image_digest)
    return {"state": "queued", "expected_sha": expected_sha, "supported": True}

  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", queue)
  request = dc.request_reviewed_rebuild(
    db=SimpleNamespace(), plan_id="a" * 64, current_sha="1" * 40,
    target_sha=target, image_digest=echoed,
  )

  if accepted:
    assert (await request)["state"] == "queued"
    assert sent == [prepared_for]  # never an unpinned request
  else:
    with pytest.raises(dc.DeploymentControlError) as refused:
      await request
    assert refused.value.code == "update_plan_invalid"
    assert sent == []


@pytest.mark.asyncio
async def test_queued_request_masks_the_previous_terminal_status(tmp_path, monkeypatch):
  control, inbox = _install_control(tmp_path, monkeypatch)
  (control / "status.json").write_text(
    '{"state":"succeeded","operation_id":"old",'
    '"handoff":"external-cutover-v1","request_versions":[1,2]}', encoding="utf-8",
  )
  (inbox / "request.json").write_text(json.dumps({
    "version": 1, "expected_sha": "e" * 40,
  }), encoding="utf-8")
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  status = await dc.read_rebuild_status()

  assert status["state"] == "queued"
  assert status["expected_sha"] == "e" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_request", [False, True])
async def test_retired_runtime_overlay_helper_cannot_replace_current_image(
  tmp_path, monkeypatch, pending_request,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  (control / "status.json").write_text(json.dumps({
    "state": "succeeded" if pending_request else "idle",
    "handoff": "external-cutover-v1", "request_versions": [1, 2],
    "runtime_overlay": "active-runtime-v1",
  }), encoding="utf-8")
  if pending_request:
    (inbox / "request.json").write_text(json.dumps({
      "version": 1, "expected_sha": "e" * 40,
    }), encoding="utf-8")
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  status = await dc.read_rebuild_status()

  assert status["supported"] is False
  assert status["code"] == "controller_upgrade_required"
  assert "protected-runtime" in status["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
  "update_plan_stale", "external_activation_required",
])
async def test_self_hosted_revalidates_full_review_after_controller_readiness(
  tmp_path, monkeypatch, failure,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  source_changed = False
  readiness_reads = []
  reviews = []
  read_status = dc.read_rebuild_status

  async def readiness():
    nonlocal source_changed
    status = await read_status()
    readiness_reads.append(True)
    # A slow controller read can outlast edits even after Apply's own second
    # validation. The final check must include identity and external actions,
    # not just the image requirement.
    if len(readiness_reads) == 2:
      source_changed = True
    return status

  def review(**plan):
    reviews.append(plan["current_sha"])
    if source_changed and failure == "update_plan_stale":
      raise dc.platform_update.PlatformUpdateError("update_plan_stale")
    paths = ["Dockerfile"]
    if source_changed and failure == "external_activation_required":
      paths.append("Caddyfile")
    return {
      "activation": dc.platform_activation.classify_activation(
        paths, deployment="self_hosted",
      ),
    }

  async def apply(**_plan):
    return _prepared_record()

  monkeypatch.setattr(dc, "read_rebuild_status", readiness)
  monkeypatch.setattr(dc.platform_update, "reviewed_container_rebuild_plan", review)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", apply)

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.request_reviewed_rebuild(
      db=None, plan_id="a" * 64, current_sha="1" * 40,
      target_sha="d" * 40, image_digest=None,
    )

  # Preparing never moves the live source, so the final check runs against
  # the same reviewed commit and a failure simply leaves the update prepared.
  assert exc.value.code == failure
  assert len(readiness_reads) == 2
  assert reviews == ["1" * 40, "1" * 40]
  assert not (inbox / "request.json").exists()


@pytest.mark.asyncio
async def test_self_hosted_dispatch_refuses_invalid_target(tmp_path, monkeypatch):
  _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_self_hosted_rebuild(
      expected_sha="", final_check=lambda: pytest.fail("invalid target was checked"),
    )
  assert exc.value.code == "target_unavailable"


@pytest.mark.asyncio
async def test_status_reports_unconfigured_self_host(monkeypatch):
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(dc, "_configured", lambda: False)

  status = await dc.read_rebuild_status()

  assert status["supported"] is False
  assert status["code"] == "not_configured"


@pytest.mark.asyncio
async def test_legacy_host_helper_is_visible_but_cannot_queue_replacement(
  tmp_path, monkeypatch,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  (control / "status.json").write_text('{"state":"idle"}', encoding="utf-8")
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  status = await dc.read_rebuild_status()

  assert status["supported"] is False
  assert status["code"] == "controller_upgrade_required"
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_self_hosted_rebuild(
      expected_sha="a" * 40,
      final_check=lambda: pytest.fail("unsupported controller reached final check"),
    )
  assert exc.value.code == "controller_upgrade_required"
  assert not (inbox / "request.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("installed", [None, "6", True, -1, "older"])
async def test_host_helper_below_the_release_protocol_cannot_queue_replacement(
  tmp_path, monkeypatch, installed, helper_gate,
):
  # Production 2026-10-12: the recovery fix was merged but the host still ran
  # the old helper, so the next replacement took the same fatal path. A helper
  # whose installer never certified the served release's protocol may still
  # report status, but must not be sent a replacement.
  control, inbox = _install_control(tmp_path, monkeypatch)
  status = {"state": "idle", "handoff": "external-cutover-v1", "request_versions": [1, 2]}
  if installed == "older":
    status["helper_protocol"] = dc._required_helper_protocol() - 1
  elif installed is not None:
    status["helper_protocol"] = installed
  (control / "status.json").write_text(json.dumps(status), encoding="utf-8")
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  assert (await dc.read_rebuild_status())["supported"] is True
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_self_hosted_rebuild(
      expected_sha="a" * 40,
      final_check=lambda: pytest.fail("outdated helper reached final check"),
    )
  assert exc.value.code == "controller_upgrade_required"
  assert "install-rebuild-helper.sh" in exc.value.message
  assert not (inbox / "request.json").exists()


def _release_repo(tmp_path, *requirements):
  repo = tmp_path / "platform"
  (repo / "deployment").mkdir(parents=True)
  env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
  subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
  shas = []
  for value in requirements:
    marker = repo / "deployment" / "self-hosted-helper.required"
    if value is None:
      marker.unlink(missing_ok=True)
      (repo / "README").write_text(str(len(shas)))
    else:
      marker.write_text(f"{value}\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "r"], check=True, env=env)
    shas.append(subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                               env=env, capture_output=True, text=True).stdout.strip())
  return repo, shas


@pytest.mark.asyncio
async def test_target_release_requiring_a_newer_helper_is_refused_before_dispatch(
  tmp_path, monkeypatch, helper_gate,
):
  # The served source can lag the target it is about to install. A target that
  # advances the requirement past the host's certified protocol must not reach
  # the old helper, whichever source is serving.
  monkeypatch.setattr(dc, "_required_helper_protocol", _REQUIRED_HELPER_PROTOCOL)
  served = _REQUIRED_HELPER_PROTOCOL()
  repo, (newer, older, unmarked) = _release_repo(tmp_path, served + 1, served - 1, None)
  monkeypatch.setattr(dc.platform_update, "PLATFORM_REPO", repo)
  assert dc._required_helper_protocol(newer) == served + 1
  assert dc._required_helper_protocol(older) == served
  assert dc._required_helper_protocol("f" * 40) is None  # not a fetched commit
  control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_self_hosted_rebuild(
      expected_sha=newer, final_check=lambda: pytest.fail("newer requirement reached final check"),
    )
  assert exc.value.code == "controller_upgrade_required"
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_self_hosted_rebuild(expected_sha="f" * 40, final_check=lambda: None)
  assert exc.value.code == "helper_requirement_unavailable"
  assert not (inbox / "request.json").exists()
  for target in (older, unmarked):
    status = await dc._request_self_hosted_rebuild(expected_sha=target, final_check=lambda: None)
    assert status["state"] == "queued"
    (inbox / "request.json").unlink()


def test_host_helper_certification_is_read_from_host_status_and_fails_closed(
  tmp_path, monkeypatch,
):
  # Activation reads the same certified protocol that gates dispatch, so the
  # helper migration stops being owed once the host installer certified it.
  monkeypatch.setattr(dc, "_required_helper_protocol", _REQUIRED_HELPER_PROTOCOL)
  served = _REQUIRED_HELPER_PROTOCOL()
  repo, (newer,) = _release_repo(tmp_path, served + 1)
  monkeypatch.setattr(dc.platform_update, "PLATFORM_REPO", repo)
  control, inbox = _install_control(tmp_path, monkeypatch)
  assert dc.host_helper_meets_release() is True
  assert dc.host_helper_meets_release(newer) is False
  assert dc.host_helper_meets_release("f" * 40) is False  # unreadable requirement

  status = json.loads((control / "status.json").read_text())
  (control / "status.json").write_text(json.dumps({**status, "helper_protocol": served + 1}))
  assert dc.host_helper_meets_release(newer) is True
  # A queued, still unclaimed request does not hide the installed helper.
  (inbox / "request.json").write_text(json.dumps({"expected_sha": "a" * 40, "nonce": "n"}))
  assert dc.host_helper_meets_release(newer) is True

  (control / "status.json").unlink()
  assert dc.host_helper_meets_release() is False

  def unreadable():
    raise PermissionError("inbox not searchable")

  monkeypatch.setattr(dc, "_read_host_status", unreadable)
  assert dc.host_helper_meets_release() is False  # status reads never raise


@pytest.mark.asyncio
async def test_outdated_helper_is_refused_before_an_update_is_prepared(
  tmp_path, monkeypatch, helper_gate,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  (control / "status.json").write_text(json.dumps({
    "state": "idle", "handoff": "external-cutover-v1", "request_versions": [1, 2],
  }), encoding="utf-8")
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(dc.platform_update, "read_prepared_update", lambda: None)
  _install_reviewed_image_plan(monkeypatch)

  async def must_not_prepare(**_plan):
    pytest.fail("an outdated helper left a prepared update behind")

  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", must_not_prepare)
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.request_reviewed_rebuild(
      db=None, plan_id="p" * 64, current_sha="a" * 40, target_sha="c" * 40, image_digest=None,
    )
  assert exc.value.code == "controller_upgrade_required"
  assert not (inbox / "request.json").exists()


@pytest.mark.asyncio
async def test_outdated_helper_recovery_status_stays_visible(tmp_path, monkeypatch):
  control, _inbox = _install_control(tmp_path, monkeypatch)
  (control / "status.json").write_text(json.dumps({
    "state": "needs_recovery", "code": "handoff_boot_unconfirmed",
    "operation_id": "a" * 32, "handoff": "external-cutover-v1",
    "request_versions": [1, 2], "worker_revision": 9,
  }), encoding="utf-8")
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  status = await dc.read_rebuild_status()

  assert status["supported"] is True
  assert status["state"] == "needs_recovery"


def test_prepare_path_requires_matching_root_owned_operation(tmp_path, monkeypatch):
  control, _inbox = _install_control(tmp_path, monkeypatch)
  operation = "a" * 32
  (control / "status.json").write_text(json.dumps({
    "state": "preparing", "operation_id": operation,
  }), encoding="utf-8")

  assert dc.replacement_ready_path(operation) == \
    control / "inbox" / f"ready-{operation}"
  with pytest.raises(dc.DeploymentControlError):
    dc.replacement_ready_path("b" * 32)


@pytest.mark.asyncio
async def test_finish_uses_durable_exact_digest_without_discovering_new_release(monkeypatch):
  async def status():
    return {"expected_sha": "a" * 40, "image_digest": _TEST_DIGEST, "state": "failed"}

  async def must_not_discover():
    raise AssertionError("Finish must not move to an unrelated release")

  monkeypatch.setattr(dc, "read_rebuild_status", status)
  monkeypatch.setattr(dc, "latest_official_release", must_not_discover)
  assert await dc.applied_release_digest("a" * 40) == _TEST_DIGEST


@pytest.mark.asyncio
async def test_finish_names_the_reviewed_image_after_a_newer_release(monkeypatch):
  # A parked or applied update records the image it reviewed, so Finish still
  # names it after the account service moves on to a newer latest release.
  monkeypatch.setattr(dc.platform_update, "platform_update_progress", lambda: {
    "target_sha": "a" * 40, "image_digest": _TEST_DIGEST,
  })

  async def must_not_look_elsewhere():
    raise AssertionError("the recorded review already names the image")

  monkeypatch.setattr(dc, "read_rebuild_status", must_not_look_elsewhere)
  monkeypatch.setattr(dc, "latest_official_release", must_not_look_elsewhere)
  assert await dc.applied_release_digest("a" * 40) == _TEST_DIGEST


@pytest.mark.asyncio
async def test_finish_refuses_to_substitute_latest_image(monkeypatch):
  async def status():
    return {"expected_sha": "b" * 40, "image_digest": _TEST_DIGEST}

  monkeypatch.setattr(dc, "read_rebuild_status", status)
  _install_latest_release(monkeypatch, sha="c" * 40)
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.applied_release_digest("a" * 40)
  assert exc.value.code == "applied_image_unavailable"


@pytest.mark.asyncio
async def test_finish_can_verify_applied_release_when_it_is_still_latest(monkeypatch):
  async def status():
    return {"state": "idle"}

  monkeypatch.setattr(dc, "read_rebuild_status", status)
  _install_latest_release(monkeypatch)
  assert await dc.applied_release_digest("a" * 40) == _TEST_DIGEST


def test_finish_target_reports_unprovable_source_as_actionable_failure(monkeypatch):
  def unavailable():
    raise dc.platform_update.PlatformUpdateError("applied_release_unavailable")

  monkeypatch.setattr(dc.platform_update, "applied_release_sha", unavailable)
  with pytest.raises(dc.DeploymentControlError) as exc:
    dc.applied_release_sha()
  assert exc.value.code == "target_unavailable"


def test_concurrent_request_never_overwrites_an_already_reviewed_target(tmp_path, monkeypatch):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  original_link = dc.os.link

  def another_request_wins(source, destination):
    destination.write_text(json.dumps({"version": 1, "expected_sha": "b" * 40}))
    original_link(source, destination)

  monkeypatch.setattr(dc.os, "link", another_request_wins)
  with pytest.raises(dc.DeploymentControlError) as exc:
    dc._write_request("a" * 40, "0" * 32)
  assert exc.value.code == "already_running"
  assert json.loads((inbox / "request.json").read_text())["expected_sha"] == "b" * 40
  assert sorted(path.name for path in inbox.iterdir()) == ["request.json"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["activation_needed", "conflict", "rolled_back"])
async def test_managed_update_prepares_before_cutover_and_keeps_its_failures(monkeypatch, outcome):
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  monkeypatch.setattr(dc, "managed_cutover_ready", lambda: True)
  calls = []
  def verify(**plan):
    calls.append(("verify", plan["current_sha"]))
    return {"activation": {"level": "image_rebuild", "required_actions": ["image_rebuild"]}}
  monkeypatch.setattr(dc.platform_update, "reviewed_container_rebuild_plan", verify)
  async def status():
    return {"supported": True, "state": "idle"}
  async def apply(**plan):
    calls.append(("apply", plan["target_sha"]))
    assert plan["current_sha"] == "1" * 40
    return _prepared_record("2" * 40) if outcome == "activation_needed" else {"state": outcome}
  async def cutover(sha, digest, *, final_check):
    final_check()
    calls.append(("cutover", sha))
    return {"state": "queued"}
  monkeypatch.setattr(dc, "read_rebuild_status", status)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", apply)
  monkeypatch.setattr(dc, "_request_managed_rebuild", cutover)
  result = await dc.request_reviewed_rebuild(db=None, plan_id="a" * 64, current_sha="1" * 40, target_sha="2" * 40, image_digest=_TEST_DIGEST)
  if outcome == "activation_needed":
    assert result["state"] == "queued"
    assert [name for name, _ in calls] == ["verify", "apply", "verify", "cutover"]
  else:
    assert result["state"] == outcome
    assert [name for name, _ in calls] == ["verify", "apply"]


@pytest.mark.asyncio
async def test_managed_update_refuses_a_stale_final_check_and_stays_prepared(monkeypatch):
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  _install_source_apply(monkeypatch)
  reviews = []
  def verify(**plan):
    reviews.append(plan["current_sha"])
    if len(reviews) == 2:
      raise dc.platform_update.PlatformUpdateError("update_plan_stale")
    return {"activation": {"level": "image_rebuild", "required_actions": ["image_rebuild"]}}
  monkeypatch.setattr(dc.platform_update, "reviewed_container_rebuild_plan", verify)
  async def cutover(sha, digest, *, final_check):
    final_check()
    pytest.fail("a stale review must never reach the cutover")
  monkeypatch.setattr(dc, "_request_managed_rebuild", cutover)
  with pytest.raises(dc.DeploymentControlError) as error:
    await dc.request_reviewed_rebuild(db=None, plan_id="a" * 64, current_sha="1" * 40, target_sha="2" * 40, image_digest=_TEST_DIGEST)
  assert error.value.code == "update_plan_stale"


@pytest.mark.asyncio
@pytest.mark.parametrize("refusing_check", [1, 2])
async def test_rebuild_confirmation_on_a_work_branch_says_to_return_to_main(
  monkeypatch, refusing_check,
):
  """Refreshing does not move the checkout back, so the refusal says what does,
  whether the branch moved before the first check or before dispatch."""
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  _install_source_apply(monkeypatch)
  reviews = []

  def verify(**plan):
    reviews.append(plan["current_sha"])
    if len(reviews) == refusing_check:
      raise dc.platform_update.PlatformUpdateError("platform_source_off_main")
    return {"activation": {"level": "image_rebuild", "required_actions": ["image_rebuild"]}}

  async def cutover(sha, digest, *, final_check):
    final_check()
    pytest.fail("a refused review must never reach the cutover")

  monkeypatch.setattr(dc.platform_update, "reviewed_container_rebuild_plan", verify)
  monkeypatch.setattr(dc, "_request_managed_rebuild", cutover)

  with pytest.raises(dc.DeploymentControlError) as error:
    await dc.request_reviewed_rebuild(
      db=None, plan_id="a" * 64, current_sha="1" * 40, target_sha="2" * 40,
      image_digest=_TEST_DIGEST,
    )

  assert error.value.code == "platform_source_off_main"
  assert error.value.message == dc.platform_update.SOURCE_OFF_MAIN_MESSAGE
  assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_finishing_a_prepared_update_checks_the_branch_before_dispatch(
  monkeypatch,
):
  """An update prepared earlier skips the review, but its swap still needs
  main: the dispatch's final check must not be a no-op."""
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  record = _prepared_record(target="2" * 40)
  monkeypatch.setattr(dc.platform_update, "read_prepared_update", lambda: record)
  monkeypatch.setattr(dc.platform_update, "release_image_digest", lambda *_a: None)
  monkeypatch.setattr(dc.platform_update, "frozen_image_sha", lambda: "1" * 40)

  def off_main(*_a, **_kw):
    raise dc.platform_update.PlatformUpdateError("platform_source_off_main")

  monkeypatch.setattr(dc.platform_update, "require_update_branch", off_main)

  async def dispatch(*, expected_sha, final_check, image_digest):
    final_check()
    pytest.fail("a work branch must never reach the host request")

  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", dispatch)

  with pytest.raises(dc.DeploymentControlError) as error:
    await dc.request_reviewed_rebuild(
      db=None, plan_id="a" * 64, current_sha="1" * 40, target_sha="2" * 40,
      image_digest=None,
    )

  assert error.value.code == "platform_source_off_main"
  assert error.value.message == dc.platform_update.SOURCE_OFF_MAIN_MESSAGE


@pytest.mark.asyncio
async def test_a_bind_refused_for_a_work_branch_says_to_return_to_main(
  tmp_path, monkeypatch,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  def off_main(*_a, **_kw):
    raise dc.platform_update.PlatformUpdateError("platform_source_off_main")

  monkeypatch.setattr(dc.platform_update, "bind_update_operation", off_main)

  with pytest.raises(dc.DeploymentControlError) as refused:
    await dc._request_self_hosted_rebuild(
      expected_sha="c" * 40, final_check=lambda: None,
    )

  assert refused.value.code == "platform_source_off_main"
  assert refused.value.message == dc.platform_update.SOURCE_OFF_MAIN_MESSAGE
  assert not (inbox / "request.json").exists()


@pytest.mark.asyncio
async def test_a_bind_refused_for_a_held_main_says_to_free_it(
  tmp_path, monkeypatch,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  def held(*_a, **_kw):
    raise dc.platform_update.PlatformUpdateError("platform_main_held_elsewhere")

  monkeypatch.setattr(dc.platform_update, "bind_update_operation", held)

  with pytest.raises(dc.DeploymentControlError) as refused:
    await dc._request_self_hosted_rebuild(
      expected_sha="c" * 40, final_check=lambda: None,
    )

  assert refused.value.code == "platform_main_held_elsewhere"
  assert refused.value.message == dc.platform_update.MAIN_HELD_ELSEWHERE_MESSAGE
  assert not (inbox / "request.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('deployment,path', [
  ('self_hosted', 'Caddyfile'),
  ('self_hosted', 'deployment/self-hosted-helper.required'),
  ('self_hosted', 'deployment/self-hosted-topology.required'),
  ('railway', 'deployment/railway-topology.required'),
])
@pytest.mark.parametrize('change_after_apply', [False, True])
async def test_mixed_activation_cannot_dispatch_replacement(monkeypatch, deployment, path, change_after_apply):
  monkeypatch.setattr(dc.platform_activation, 'deployment_kind', lambda: deployment)
  calls = []
  def review(**plan):
    paths = ['Dockerfile']
    if not change_after_apply or 'apply' in calls:
      paths.append(path)
    return {'activation': dc.platform_activation.classify_activation(paths, deployment=deployment)}
  async def ready():
    return {'supported': True, 'state': 'idle'}
  async def apply(**plan):
    calls.append('apply')
    return _prepared_record()
  async def forbidden(*args, **kwargs):
    kwargs['final_check']()  # every dispatch runs the final review first
    pytest.fail('independent deployment work must never dispatch a container replacement')
  monkeypatch.setattr(dc.platform_update, 'reviewed_container_rebuild_plan', review)
  monkeypatch.setattr(dc.platform_update, 'prepare_platform_update', apply)
  monkeypatch.setattr(dc, 'read_rebuild_status', ready)
  for name in ('_request_self_hosted_rebuild', '_request_managed_rebuild'):
    monkeypatch.setattr(dc, name, forbidden)
  with pytest.raises(dc.DeploymentControlError) as error:
    await dc.request_reviewed_rebuild(db=None, plan_id='a'*64, current_sha='1'*40, target_sha='2'*40, image_digest=_TEST_DIGEST if deployment == 'railway' else None)
  assert error.value.code == 'external_activation_required'
  assert calls == (['apply'] if change_after_apply else [])


@pytest.mark.asyncio
async def test_python_dependency_replacement_stops_before_source_apply(monkeypatch):
  """An image without the boot transaction cannot hand the swap to the
  target image, so it still refuses source that needs new packages."""
  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda: "self_hosted",
  )
  monkeypatch.setattr(dc.platform_update, "image_activates_updates", lambda: False)
  monkeypatch.setattr(
    dc.platform_update,
    "reviewed_container_rebuild_plan",
    lambda **_plan: {
      "activation": dc.platform_activation.classify_activation(
        ["backend/requirements.lock"], deployment="self_hosted",
      ),
    },
  )

  async def forbidden(*_args, **_kwargs):
    pytest.fail("image-dependent source must not be applied in the old image")

  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", forbidden)

  with pytest.raises(dc.DeploymentControlError) as error:
    await dc.request_reviewed_rebuild(
      db=None, plan_id="a" * 64, current_sha="1" * 40,
      target_sha="2" * 40, image_digest=None,
    )

  assert error.value.code == "external_activation_required"
  assert "Python packages" in error.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("incoming_paths", [[], ["Dockerfile"]])
async def test_existing_python_drift_does_not_block_image_replacement(
  monkeypatch, incoming_paths,
):
  monkeypatch.setattr(
    dc.platform_activation, "deployment_kind", lambda: "self_hosted",
  )
  combined_paths = ["backend/requirements.lock", *incoming_paths]
  monkeypatch.setattr(
    dc.platform_update,
    "reviewed_container_rebuild_plan",
    lambda **_plan: {
      "activation": dc.platform_activation.classify_activation(
        combined_paths, deployment="self_hosted",
      ),
      "incoming_activation": dc.platform_activation.classify_activation(
        incoming_paths, deployment="self_hosted",
      ),
    },
  )

  async def status():
    return {"supported": True, "state": "idle"}

  async def apply(**_plan):
    return _prepared_record()

  async def replace(*, expected_sha, final_check, image_digest=None):
    final_check()
    return {"state": "queued", "expected_sha": expected_sha}

  monkeypatch.setattr(dc, "read_rebuild_status", status)
  monkeypatch.setattr(dc.platform_update, "prepare_platform_update", apply)
  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", replace)

  result = await dc.request_reviewed_rebuild(
    db=None, plan_id="a" * 64, current_sha="1" * 40,
    target_sha="2" * 40, image_digest=None,
  )

  assert result["state"] == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize('deployment,path', [
  ('self_hosted', 'scripts/install-rebuild-helper.sh'),
  ('self_hosted', 'scripts/mobius-rebuild-host.py'),
  ('self_hosted', 'docker-compose.yml'),
  ('self_hosted', 'docker-compose.prod.yml'),
  ('railway', 'railway.toml'),
])
async def test_compatible_deployment_source_does_not_block_reviewed_replacement(
  monkeypatch, deployment, path,
):
  monkeypatch.setattr(dc.platform_activation, 'deployment_kind', lambda: deployment)
  calls = []

  def review(**_plan):
    return {
      'activation': dc.platform_activation.classify_activation(
        ['Dockerfile', path], deployment=deployment,
      ),
    }

  async def ready():
    return {'supported': True, 'state': 'idle'}

  async def apply(**_plan):
    calls.append('apply')
    return _prepared_record()

  async def self_hosted(*, expected_sha, final_check, image_digest=None):
    final_check()
    calls.append(('replace', expected_sha))
    return {'state': 'queued'}

  async def managed(expected_sha, image_digest, *, final_check):
    final_check()
    calls.append(('replace', expected_sha, image_digest))
    return {'state': 'queued'}

  monkeypatch.setattr(dc.platform_update, 'reviewed_container_rebuild_plan', review)
  monkeypatch.setattr(dc.platform_update, 'prepare_platform_update', apply)
  monkeypatch.setattr(dc, 'read_rebuild_status', ready)
  monkeypatch.setattr(dc, '_request_self_hosted_rebuild', self_hosted)
  monkeypatch.setattr(dc, '_request_managed_rebuild', managed)

  result = await dc.request_reviewed_rebuild(
    db=None, plan_id='a' * 64, current_sha='1' * 40,
    target_sha='2' * 40,
    image_digest=_TEST_DIGEST if deployment == 'railway' else None,
  )

  assert result['state'] == 'queued'
  assert calls[0] == 'apply'
  assert calls[1][0] == 'replace'


def _write_host_status(control, **fields):
  base = {"handoff": "external-cutover-v1", "request_versions": [1, 2],
          "helper_protocol": dc._required_helper_protocol()}
  base.update(fields)
  (control / "status.json").write_text(json.dumps(base), encoding="utf-8")


@pytest.mark.asyncio
async def test_unclaimed_request_stays_queued_with_operator_guidance(
  tmp_path, monkeypatch,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  request = inbox / "request.json"
  request.write_text(
    json.dumps({"version": 1, "expected_sha": "e" * 40}), encoding="utf-8",
  )
  # The host path unit never claimed it: the request has aged past the bound.
  old = (
    datetime.now(timezone.utc)
    - timedelta(seconds=dc._UNCLAIMED_REQUEST_BOUND_S + 60)
  ).timestamp()
  os.utime(request, (old, old))

  status = await dc.read_rebuild_status()

  assert status["state"] == "queued"
  assert status["code"] == "host_helper_unclaimed"
  assert "mobius-rebuild.path" in status["message"]
  assert status["expected_sha"] == "e" * 40
  assert status["updated_at"]  # a "started N min ago" the UI can render
  # Still queued: nothing may start beside it until the owner withdraws it.
  with pytest.raises(dc.DeploymentControlError):
    dc._ensure_can_rebuild(status)


@pytest.mark.asyncio
async def test_freshly_queued_request_reports_queued_with_a_start_time(
  tmp_path, monkeypatch,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  (inbox / "request.json").write_text(
    json.dumps({"version": 1, "expected_sha": "e" * 40}), encoding="utf-8",
  )

  status = await dc.read_rebuild_status()

  assert status["state"] == "queued"
  assert status["expected_sha"] == "e" * 40
  assert status["updated_at"]


@pytest.mark.asyncio
async def test_a_long_running_stage_stays_active_and_is_never_relabeled(
  tmp_path, monkeypatch,
):
  """A slow pull or deploy is still running: reporting it as anything else
  would let a second replacement start beside it."""
  control, _inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
  _write_host_status(
    control, state="preparing", operation_id="a" * 32, expected_sha="e" * 40,
    updated_at=old, message="Downloading and checking the official image.",
  )

  status = await dc.read_rebuild_status()

  assert status["state"] == "preparing"
  assert status["updated_at"] == old
  with pytest.raises(dc.DeploymentControlError):
    dc._ensure_can_rebuild(status)


@pytest.mark.asyncio
async def test_active_stage_reports_the_controller_stage_message(tmp_path, monkeypatch):
  control, _inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  _write_host_status(
    control, state="preparing", operation_id="a" * 32, expected_sha="e" * 40,
    updated_at=datetime.now(timezone.utc).isoformat(),
    message="Downloading and checking the official image.",
  )

  status = await dc.read_rebuild_status()

  assert status["state"] == "preparing"
  assert status["message"] == "Downloading and checking the official image."


@pytest.mark.asyncio
async def test_withdraw_unclaimed_request_lets_a_retry_through(
  tmp_path, monkeypatch,
):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  (inbox / "request.json").write_text(
    json.dumps({"version": 1, "expected_sha": "e" * 40}), encoding="utf-8",
  )

  status = await dc.withdraw_unclaimed_host_request()

  assert not (inbox / "request.json").exists()
  assert status["state"] == "idle"
  dc._ensure_can_rebuild(status)


@pytest.mark.asyncio
async def test_withdraw_absent_request_is_idempotent(tmp_path, monkeypatch):
  _control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  status = await dc.withdraw_unclaimed_host_request()

  assert not (inbox / "request.json").exists()
  assert status["state"] == "idle"


@pytest.mark.asyncio
async def test_withdraw_is_not_supported_on_railway(monkeypatch):
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "railway")
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.withdraw_unclaimed_host_request()
  assert exc.value.code == "not_supported"


@pytest.mark.asyncio
async def test_a_host_helper_without_request_nonces_must_be_reinstalled(
  tmp_path, monkeypatch,
):
  """Only a helper that echoes the app's nonce lets the exact replacement
  confirm an update, so an older helper is reported as needing an upgrade."""
  control, _inbox = _install_control(tmp_path, monkeypatch)
  _write_host_status(control, state="idle", request_versions=[1])
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  status = await dc.read_rebuild_status()

  assert status["supported"] is False
  assert status["code"] == "controller_upgrade_required"


@pytest.mark.asyncio
async def test_finish_restarts_instead_of_replacing_when_the_target_image_runs(
  monkeypatch,
):
  _install_reviewed_image_plan(monkeypatch)
  monkeypatch.setattr(
    dc.platform_update, "read_prepared_update", lambda: _prepared_record("b" * 40),
  )
  monkeypatch.setattr(dc.platform_update, "frozen_image_sha", lambda: "b" * 40)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.request_reviewed_rebuild(
      db=None, plan_id="p", current_sha="a" * 40, target_sha="b" * 40,
      image_digest=None,
    )

  assert exc.value.code == "restart_to_finish"


@pytest.mark.asyncio
async def test_railway_reporting_no_change_for_another_image_is_inconsistent(
  tmp_path, monkeypatch, bound_operations,
):
  _install_managed_cutover_marker(tmp_path, monkeypatch)
  monkeypatch.setattr(
    dc, "get_settings", lambda: type("S", (), {"data_dir": str(tmp_path)})(),
  )
  monkeypatch.setattr(
    dc, "_managed_request",
    lambda _method, _suffix, _payload=None: {
      "state": "no_change", "expected_sha": "a" * 40, "image_digest": _TEST_DIGEST,
    },
  )

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc._request_managed_rebuild("a" * 40, _TEST_DIGEST)

  assert exc.value.code == "controller_inconsistent"
  assert bound_operations == []


@pytest.mark.asyncio
async def test_package_updates_wait_for_an_image_that_runs_the_boot_transaction(
  monkeypatch,
):
  monkeypatch.setattr(
    dc.platform_update, "reviewed_container_rebuild_plan",
    lambda **plan: {
      **plan,
      "activation": {
        "level": "image_rebuild", "required_actions": ["image_rebuild"],
        "reasons": [{"code": "python_dependencies"}],
      },
    },
  )
  monkeypatch.setattr(dc.platform_update, "read_prepared_update", lambda: None)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(dc.platform_update, "image_activates_updates", lambda: False)

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.request_reviewed_rebuild(
      db=None, plan_id="p", current_sha="a" * 40, target_sha="b" * 40,
      image_digest=None,
    )
  assert exc.value.code == "external_activation_required"

  monkeypatch.setattr(dc.platform_update, "image_activates_updates", lambda: True)
  _install_source_apply(monkeypatch)
  prepared = []

  async def request(**kwargs):
    prepared.append(kwargs)
    return {"state": "queued"}

  monkeypatch.setattr(dc, "_request_self_hosted_rebuild", request)
  await dc.request_reviewed_rebuild(
    db=None, plan_id="p", current_sha="a" * 40, target_sha="b" * 40,
    image_digest=None,
  )
  assert prepared


@pytest.mark.asyncio
async def test_a_request_that_is_never_published_releases_its_binding(
  tmp_path, monkeypatch, bound_operations,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  (inbox / "request.json").write_text("{}", encoding="utf-8")  # another request won
  monkeypatch.setattr(dc, "read_rebuild_status", lambda: _idle_host_status())

  with pytest.raises(dc.DeploymentControlError):
    await dc._request_self_hosted_rebuild(
      expected_sha="c" * 40, final_check=lambda: None,
    )

  bound = bound_operations[0][2]
  assert bound_operations == [
    ("bind", "c" * 40, bound), ("unbind", "c" * 40, bound),
  ]


async def _idle_host_status():
  return {"supported": True, "state": "idle"}


@pytest.mark.asyncio
async def test_withdrawing_an_unclaimed_request_releases_exactly_its_binding(
  tmp_path, monkeypatch, bound_operations,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  monkeypatch.setattr(
    dc.platform_update, "read_prepared_update", lambda: _prepared_record("c" * 40),
  )
  nonce = "e" * 32
  (inbox / "request.json").write_text(json.dumps({
    "version": 2, "expected_sha": "c" * 40, "nonce": nonce,
  }), encoding="utf-8")

  await dc.withdraw_unclaimed_host_request()

  assert not (inbox / "request.json").exists()
  assert bound_operations == [
    ("unbind", "c" * 40, {"controller": "host", "id": nonce}),
  ]
  # A request the helper already claimed is not ours to release.
  bound_operations.clear()
  await dc.withdraw_unclaimed_host_request()
  assert bound_operations == []


@pytest.mark.asyncio
async def test_unresolved_host_recovery_keeps_exact_binding_and_status_even_with_inbox(
  tmp_path, monkeypatch, bound_operations,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  nonce = "e" * 32
  target = "c" * 40
  operation = {"controller": "host", "id": nonce}
  prepared_path = tmp_path / "prepared-update.json"
  prepared = {**_prepared_record(target), "operation": operation}
  prepared_path.write_text(json.dumps(prepared), encoding="utf-8")
  monkeypatch.setattr(dc.platform_update, "PREPARED_UPDATE_PATH", prepared_path)
  monkeypatch.setattr(dc.platform_update, "RECONCILE_LOCK", tmp_path / "reconcile.lock")
  monkeypatch.setattr(dc.platform_update, "CONFLICT_FLAG", tmp_path / "no-conflict.json")
  journal = control / "transaction.json"
  journal.write_text(json.dumps({"operation": "original", "request_nonce": nonce}), encoding="utf-8")
  original = {
    "state": "needs_recovery", "request_nonce": nonce, "expected_sha": target,
    "operation_id": "original", "message": "Host recovery required.",
    "handoff": "external-cutover-v1", "request_versions": [1, 2],
  }
  (control / "status.json").write_text(json.dumps(original), encoding="utf-8")
  queued = {"version": 2, "expected_sha": target, "nonce": "f" * 32}
  (inbox / "request.json").write_text(json.dumps(queued), encoding="utf-8")

  status = await dc.read_rebuild_status()
  assert status["state"] == "needs_recovery"
  assert status["request_nonce"] == nonce
  assert status["operation_id"] == "original"
  assert dc._host_request_ended(nonce) is False
  with pytest.raises(dc.DeploymentControlError, match="unresolved container replacement") as exc:
    await dc.release_ended_binding()
  assert exc.value.code == "recovery_required"
  assert bound_operations == []
  with pytest.raises(dc.platform_update.PlatformUpdateError, match="update_operation_bound"):
    dc.platform_update.cancel_unfinished_update(repo=tmp_path)
  for action in (
    lambda: dc._request_self_hosted_rebuild(expected_sha=target, final_check=lambda: None),
    dc.withdraw_unclaimed_host_request,
  ):
    with pytest.raises(dc.DeploymentControlError) as exc:
      await action()
    assert exc.value.code == "recovery_required"
  assert json.loads(journal.read_text(encoding="utf-8"))["operation"] == "original"
  assert json.loads(prepared_path.read_text(encoding="utf-8")) == prepared
  assert json.loads((inbox / "request.json").read_text(encoding="utf-8")) == queued
  assert bound_operations == []


@pytest.mark.asyncio
async def test_recovery_refuses_cancel_even_without_a_prepared_binding(
  tmp_path, monkeypatch,
):
  control, _inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  (control / "status.json").write_text(json.dumps({
    "state": "needs_recovery", "handoff": "external-cutover-v1",
    "request_versions": [1, 2],
  }), encoding="utf-8")
  monkeypatch.setattr(dc.platform_update, "read_prepared_update", lambda: None)
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.release_ended_binding()
  assert exc.value.code == "recovery_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["failed", "rolled_back", "no_change"])
async def test_safe_terminal_host_status_releases_binding_and_allows_retry(
  tmp_path, monkeypatch, bound_operations, state,
):
  control, _inbox = _install_control(tmp_path, monkeypatch)
  monkeypatch.setattr(dc.platform_activation, "deployment_kind", lambda: "self_hosted")
  old = {"controller": "host", "id": "e" * 32}
  target = "c" * 40
  monkeypatch.setattr(
    dc.platform_update, "read_prepared_update",
    lambda: {**_prepared_record(target), "operation": old},
  )
  (control / "status.json").write_text(json.dumps({
    "state": state, "request_nonce": old["id"], "expected_sha": target,
    "handoff": "external-cutover-v1", "request_versions": [1, 2],
    "helper_protocol": dc._required_helper_protocol(),
  }), encoding="utf-8")
  await dc.release_ended_binding()
  assert bound_operations == [("unbind", target, old)]
  outcome = await dc._request_self_hosted_rebuild(
    expected_sha=target, final_check=lambda: None,
  )
  assert outcome["state"] == "queued"
  assert bound_operations[-1][0:2] == ("bind", target)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["queued", "replacing", "verifying", "needs_recovery"])
async def test_the_owner_cannot_keep_an_update_while_its_replacement_runs(
  monkeypatch, state,
):
  record = {**_prepared_record("c" * 40), "state": "swapped",
            "operation": {"controller": "host", "id": "e" * 32}}
  monkeypatch.setattr(dc.platform_update, "read_prepared_update", lambda: record)

  async def status():
    return {"state": state, "expected_sha": "c" * 40, "request_nonce": "e" * 32,
            "operation_id": "x", "image_digest": None}

  monkeypatch.setattr(dc, "read_rebuild_status", status)
  monkeypatch.setattr(
    dc.platform_update, "status_reports_bound_operation", lambda _s, _r: True,
  )
  kept = []
  monkeypatch.setattr(dc.platform_update, "keep_settling_update", lambda: kept.append(1))

  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.keep_settling_update()

  assert exc.value.code == ("recovery_required" if state == "needs_recovery" else "already_running")
  assert kept == []


@pytest.mark.asyncio
async def test_the_owner_cannot_keep_an_update_during_its_confirmation_window(
  monkeypatch,
):
  monkeypatch.setattr(dc, "_settle_window_ends", dc.time.monotonic() + 60)
  with pytest.raises(dc.DeploymentControlError) as exc:
    await dc.keep_settling_update()
  assert exc.value.code == "confirmation_pending"


@pytest.mark.asyncio
async def test_cancel_releases_a_binding_only_when_no_replacement_runs(
  monkeypatch, bound_operations,
):
  operation = {"controller": "railway", "id": "replace_1"}
  monkeypatch.setattr(
    dc.platform_update, "read_prepared_update",
    lambda: {**_prepared_record("c" * 40), "operation": operation},
  )

  async def active():
    return {"supported": True, "state": "replacing"}

  monkeypatch.setattr(dc, "read_rebuild_status", active)
  await dc.release_ended_binding()
  assert bound_operations == []

  async def idle():
    return {"supported": True, "state": "failed"}

  monkeypatch.setattr(dc, "read_rebuild_status", idle)
  await dc.release_ended_binding()
  assert bound_operations == [("unbind", "c" * 40, operation)]


@pytest.mark.parametrize(("queued", "status", "ended"), [
  ({"nonce": "e" * 32}, {"state": "idle"}, False),  # still queued
  (None, {"state": "preparing", "request_nonce": "e" * 32}, False),  # claimed
  (None, {"state": "failed", "request_nonce": "e" * 32}, True),
  (None, {"state": "succeeded", "request_nonce": "e" * 32}, True),
  # Gone from the inbox yet never named: the helper never claimed it.
  (None, {"state": "succeeded", "request_nonce": "f" * 32}, True),
  ({"nonce": "f" * 32}, {"state": "idle"}, True),
])
def test_a_host_binding_ends_only_with_proof_the_request_cannot_run(
  tmp_path, monkeypatch, queued, status, ended,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  if queued:
    (inbox / "request.json").write_text(json.dumps({
      "version": 2, "expected_sha": "c" * 40, **queued,
    }), encoding="utf-8")
  (control / "status.json").write_text(json.dumps(status), encoding="utf-8")

  assert dc._host_request_ended("e" * 32) is ended


@pytest.mark.asyncio
async def test_a_bound_replacement_may_run_until_its_end_is_proven(
  tmp_path, monkeypatch,
):
  control, inbox = _install_control(tmp_path, monkeypatch)
  nonce = "e" * 32
  record = {**_prepared_record("c" * 40), "operation": None}
  monkeypatch.setattr(dc.platform_update, "read_prepared_update", lambda: record)
  assert await dc.bound_replacement_may_run() is False  # nothing bound

  record["operation"] = {"controller": "host", "id": nonce}
  (control / "status.json").write_text(
    json.dumps({"state": "preparing", "request_nonce": nonce}), encoding="utf-8",
  )
  assert await dc.bound_replacement_may_run() is True
  (control / "status.json").write_text(
    json.dumps({"state": "failed", "request_nonce": nonce}), encoding="utf-8",
  )
  assert await dc.bound_replacement_may_run() is False


@pytest.mark.asyncio
async def test_seeing_nothing_running_does_not_release_a_host_binding(
  tmp_path, monkeypatch, bound_operations,
):
  """A just-claimed request can look idle for a moment; only the inbox and
  the exact nonce prove its replacement ended."""
  control, inbox = _install_control(tmp_path, monkeypatch)
  nonce = "e" * 32
  monkeypatch.setattr(
    dc.platform_update, "read_prepared_update",
    lambda: {**_prepared_record("c" * 40), "operation": {"controller": "host", "id": nonce}},
  )
  (control / "status.json").write_text(
    json.dumps({"state": "preparing", "request_nonce": nonce}), encoding="utf-8",
  )

  await dc.release_ended_binding()

  assert bound_operations == []
