"""Platform restart requirements and post-restart continuation.

Pressing **Restart now** drains active work and restarts once after the current
editable backend passes the same import verdict the next boot will run. This is
not a per-file source identity gate: it only prevents a planned restart from
knowingly entering the baked recovery fallback. Once admitted, a restart
reloads whatever valid backend source is currently present.

What remains here is the *continuation*: after a restart, the interrupted chat
resumes once a later boot becomes ready, so the agent can verify whether its
change loaded. That resume is driven by an ``platform_activation`` ChatWait plus
immutable ready-boot receipts (``PlatformBootSnapshot``), with a bounded
self-heal so the agent is never pinned forever.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import timedelta
from typing import TYPE_CHECKING, Literal

from sqlalchemy import text
from sqlalchemy.orm import Session

from app import models
from app.timeutil import now_naive_utc
from app.prompt_blocks import json_block_data

if TYPE_CHECKING:
  from app.restart_util import RestartSourceInvalid

ACTIVATION_WAIT_KIND = "platform_activation"
CONDITION_VERSION = 1
# After the owner approves a restart, give a later boot this long to record a
# service-ready receipt. If none appears — the boot came up degraded, a failing
# update rolled the source back, or the restart never dispatched — resume the
# agent to verify manually instead of pinning it forever. Generous enough for a
# slow boot or container replacement, bounded enough to self-heal.
ACTIVATION_CONFIRM_DEADLINE_SECONDS = 900


def restart_condition_id(source_boot_id: str, run_id: str) -> str:
  """A stable card/wait identity for the restart offered by one run+boot."""
  digest = hashlib.sha256(
    json.dumps(
      [CONDITION_VERSION, source_boot_id, run_id],
      sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
  ).hexdigest()
  return f"platform-restart:{digest}"


def committed_platform_head() -> str | None:
  """The platform commit a restart is requested from, for its requirement.

  The resumed agent is told when the boot that answered served a tree lacking
  this commit's changes (``served_tree_divergence``). Advisory evidence only:
  any error yields None and skips that check.
  """
  try:
    from app import platform_update

    return platform_update._rev(platform_update.PLATFORM_REPO, "HEAD") or None
  except Exception:
    return None


def pending_restart_paths() -> list[str]:
  """Best-effort list of committed paths a restart would load, for card text.

  This is display-only: it never blocks or refuses a restart. Any error (dirty
  tree, missing HEAD, baked process) yields an empty list and a generic card.
  """
  try:
    from app import platform_update

    repo = platform_update.PLATFORM_REPO
    served = platform_update._served_platform_sha()
    if not served:
      return []
    head = subprocess.run(
      ["git", "-C", str(repo), "rev-parse", "HEAD"],
      capture_output=True, text=True, timeout=30, check=False,
    )
    head_sha = head.stdout.strip() if head.returncode == 0 else ""
    if not head_sha:
      return []
    changed = platform_update._activation_paths_between(repo, served, head_sha)
    pending, served_restart = platform_update._pending_activation_work(
      repo, served_to_head=changed,
    )
    return sorted({*_restart_loaded(pending), *served_restart})
  except Exception:
    return []


def uncommitted_restart_paths() -> list[str]:
  """Uncommitted paths a restart would ALSO load, for card text.

  A restart serves whatever valid source is on disk, not only the requesting
  chat's commits, so another chat's unfinished edit goes live with it. Naming
  those files lets the owner see that before pressing Restart now. Display-only
  like ``pending_restart_paths``: it reflects the tree when the card is saved,
  never blocks a restart, and any error yields an empty list.
  """
  try:
    from app import platform_activation, platform_update

    repo = platform_update.PLATFORM_REPO
    paths: set[str] = set()
    for args in (
      ("diff", "--name-only", "--no-renames", "HEAD", "--"),
      ("ls-files", "--others", "--exclude-standard"),
    ):
      proc = platform_update._git(*args, repo=repo, check=False)
      if proc.returncode != 0:
        return []
      paths.update(line.strip() for line in proc.stdout.splitlines())
    paths.discard("")
    # The server imports dual-use boot modules from the served checkout even
    # while their baked copy is image work, so their edits go live too.
    served_boot = paths.intersection(
      platform_activation.IMAGE_PLATFORM_BOOT_MODULES,
    )
    return sorted({*_restart_loaded(paths), *served_boot})
  except Exception:
    return []


def _restart_loaded(paths) -> list[str]:
  from app import platform_activation

  restart_level = platform_activation.ActivationLevel.SERVER_RESTART.value
  return sorted({
    path for path in paths
    if platform_activation.classify_activation([path])["level"]
    == restart_level
  })


def activation_wait_verdict(
  db: Session, row: models.ChatWait,
) -> tuple[Literal["met", "pending", "failed"], str]:
  """Wake one typed Restart wait after any later ready boot."""
  requirement = row.condition_json
  if (
    not isinstance(requirement, dict)
    or requirement.get("version") != CONDITION_VERSION
    or not requirement.get("source_boot_id")
    or not isinstance(requirement.get("action_id"), str)
    or not requirement["action_id"].startswith("platform-restart:")
  ):
    return "failed", "The saved activation requirement is invalid."

  approved_at = row.action_approved_at
  confirmation_deadline = (
    approved_at + timedelta(seconds=ACTIVATION_CONFIRM_DEADLINE_SECONDS)
    if approved_at is not None else None
  )
  ready_boot_query = (
    db.query(models.PlatformBootSnapshot)
    .filter(models.PlatformBootSnapshot.captured_at >= row.created_at)
    .filter(
      models.PlatformBootSnapshot.boot_id != requirement["source_boot_id"],
    )
    .filter(models.PlatformBootSnapshot.service_ready.is_(True))
  )
  # A manual redeploy long after the bounded restart window is recovery, not
  # evidence that the requested restart worked. Only a timely ready boot may
  # satisfy this activation wait.
  if confirmation_deadline is not None:
    ready_boot_query = ready_boot_query.filter(
      models.PlatformBootSnapshot.captured_at <= confirmation_deadline,
    )
  ready_boot = ready_boot_query.order_by(
    models.PlatformBootSnapshot.captured_at.desc(),
  ).first()
  if ready_boot is not None:
    # Computed once here because the verdict is persisted as the wait's
    # ``last_output``; ``activation_notice`` must rebuild identical bytes from
    # the row, so it never re-runs git itself.
    divergence = served_tree_divergence(
      requirement, ready_boot.source_kind, ready_boot.source_sha,
    )
    if divergence is not None:
      return "met", json.dumps(
        {"served_tree": divergence}, sort_keys=True, ensure_ascii=True,
      )
    return "met", READY_BOOT_OBSERVED

  # Bounded self-heal. Once the owner approved a restart, if no ready boot has
  # confirmed within the window, resume the agent to verify manually — a
  # degraded boot, a rolled-back update, or a restart that never dispatched
  # must never leave the agent waiting on a receipt that will not arrive.
  if (
    approved_at is not None
    and (now_naive_utc() - approved_at).total_seconds()
      >= ACTIVATION_CONFIRM_DEADLINE_SECONDS
  ):
    return "failed", (
      "Möbius did not confirm a ready boot after the restart. Resuming to "
      "verify the update state manually."
    )
  return "pending", ""


READY_BOOT_OBSERVED = "A later ready Möbius boot was observed."
_MISSING_COMMITS_SHOWN = 10


def served_tree_divergence(
  requirement: dict, source_kind: str | None, served_sha: str | None,
) -> dict | None:
  """Advise when the ready boot served a tree lacking the requester's changes.

  A ready boot proves the server started, not that it serves what the restart
  was requested for: the checkout may have moved to another tip before the
  boot, or the boot may have fallen back to the baked source. Decide by
  content, not commit identity, because an update records local work as new
  commits on its new base: merge the requester's ``committed_head`` into the
  served sha and report the required paths where the merge differs from what
  is served. Commits touching those paths are listed as evidence only.
  Advisory: it never changes the verdict, and anything it cannot prove is
  reported as unverified rather than as missing.
  """
  head = requirement.get("committed_head")
  paths = requirement.get("paths") or []
  if not head or not paths or served_sha == head:
    return None
  if source_kind == "baked":
    return {
      "status": "not_served_from_checkout",
      "committed_head": head,
      "advisory": (
        "The ready boot served the baked fallback, not the edited platform "
        "checkout, so the committed changes to the required paths are not "
        "active."
      ),
    }

  def unverified(reason: str) -> dict:
    return {
      "status": "unverified",
      "committed_head": head,
      "served_sha": served_sha,
      "advisory": (
        "Could not compare the served tree with the commit the restart was "
        f"requested from ({reason}); verify the required paths in the "
        "running source before reporting them active."
      ),
    }

  if source_kind != "platform" or not served_sha:
    return unverified(f"served source: {source_kind or 'unknown'}")
  try:
    from app import platform_update

    def git(*args):
      return platform_update._git(
        *args, repo=platform_update.PLATFORM_REPO, check=False, timeout=30,
      )

    for sha, name in ((served_sha, "served"), (head, "requested")):
      if not platform_update._rev(platform_update.PLATFORM_REPO, sha):
        return unverified(f"the {name} commit is not in the checkout")
    # Exit 1 is a conflict; its tree is still written, with the conflicted
    # paths listed after it. Only a conflict on a required path is unproven.
    merged = git(
      "-c", "core.quotePath=false", "merge-tree", "--write-tree", "--name-only",
      "--no-messages", served_sha, head,
    )
    if merged.returncode not in (0, 1):
      return unverified("git merge-tree failed")
    merged_tree, *conflicted = [line.strip() for line in merged.stdout.splitlines() if line.strip()]
    # Checked before comparing content: a conflicted file can still be written
    # as the served side (a modify/delete or binary conflict), which would read
    # as nothing lacking. A required path may be a directory.
    prefixes = [path.rstrip("/") + "/" for path in paths]
    if any(name in paths or name.startswith(tuple(prefixes)) for name in conflicted):
      return unverified("the served tree conflicts with the requested changes")
    lacking = git(
      "--literal-pathspecs", "-c", "core.quotePath=false", "diff", "--name-only",
      "--no-renames", served_sha, merged_tree, "--", *paths,
    )
    if lacking.returncode != 0:
      return unverified("git diff failed")
    lacking_paths = sorted({line.strip() for line in lacking.stdout.splitlines()} - {""})
    if not lacking_paths:
      return None
    log = git(
      "--literal-pathspecs", "log", "--no-merges", "--format=%H %s",
      f"{served_sha}..{head}", "--", *lacking_paths,
    )
    commits = [line for line in log.stdout.splitlines() if line.strip()]
  except Exception as exc:
    return unverified(type(exc).__name__)
  return {
    "status": "served_tree_lacks_changes",
    "committed_head": head,
    "served_sha": served_sha,
    "lacking_paths": lacking_paths,
    "commits_touching_them": commits[:_MISSING_COMMITS_SHOWN],
    "advisory": (
      f"The served tree ({served_sha[:12]}) lacks changes from the requested "
      f"head ({head[:12]}) to {len(lacking_paths)} required path(s), so those "
      "changes are NOT active even though the boot is ready. Check how the "
      "checkout moved (for example with `git reflog`) before reporting "
      "success."
    ),
  }


def capture_ready_boot_snapshot(
  db: Session, *, boot_id: str,
) -> models.PlatformBootSnapshot:
  """Capture one post-migration, post-writer restart receipt for all waiters."""
  from app import platform_update
  from app.main import service_readiness

  source_kind = "unknown"
  source_sha = None
  try:
    source_kind = platform_update.SERVING_SOURCE_FILE.read_text(
      encoding="utf-8",
    ).strip() or "unknown"
    source_sha = platform_update.SERVING_SHA_FILE.read_text(
      encoding="utf-8",
    ).strip() or None
  except OSError:
    pass
  ready = service_readiness()["ready"]
  # The caller already reached the database phase, but execute a real query in
  # this same transaction so the receipt never infers readiness from ordering.
  database_ready = db.execute(text("SELECT 1")).scalar() == 1
  service_ready = bool(database_ready and ready)

  snapshot = db.get(models.PlatformBootSnapshot, boot_id)
  if snapshot is not None:
    if snapshot.service_ready:
      from app.broadcast import get_system_broadcast
      get_system_broadcast().publish({"type": "platform_boot_ready"})
    return snapshot
  snapshot = models.PlatformBootSnapshot(boot_id=boot_id)
  db.add(snapshot)
  snapshot.source_kind = source_kind
  snapshot.source_sha = source_sha
  # Kept for the existing durable schema and historical audit rows. Restart
  # continuation deliberately does not compare a per-wait file manifest.
  snapshot.loaded_files_json = {}
  snapshot.service_ready = service_ready
  snapshot.captured_at = now_naive_utc()
  db.commit()
  db.refresh(snapshot)

  # Boot evidence is tiny, but it is process-lifetime data. Keep a bounded
  # recent audit window; active waits only evaluate later snapshots and never
  # require replaying an old one.
  try:
    stale_ids = [item[0] for item in (
      db.query(models.PlatformBootSnapshot.boot_id)
      .order_by(
        models.PlatformBootSnapshot.captured_at.desc(),
        models.PlatformBootSnapshot.boot_id.desc(),
      )
      .offset(32)
      .all()
    )]
    if stale_ids:
      db.query(models.PlatformBootSnapshot).filter(
        models.PlatformBootSnapshot.boot_id.in_(stale_ids),
      ).delete(synchronize_session=False)
      db.commit()
  except Exception:
    # Retention is housekeeping. The committed receipt remains authoritative.
    db.rollback()

  if service_ready:
    from app.broadcast import get_system_broadcast
    get_system_broadcast().publish({"type": "platform_boot_ready"})

  return snapshot


def activation_barrier_wait_id(db: Session, chat_id: str) -> str | None:
  """Return the approved restart wait that still owns chat admission.

  A deferred card keeps its activation monitor armed so a later ready boot
  can resume the interrupted Goal, but no restart is in flight and the owner
  must remain free to continue chatting.  ``action_approved_at`` is the durable
  distinction between that passive monitor and a restart the owner actually
  asked Möbius to execute.
  """
  row = db.query(models.ChatWait.id).filter(
    models.ChatWait.chat_id == chat_id, *_activation_barrier_criteria(),
  ).first()
  return row[0] if row is not None else None


def activation_barrier_chat_ids(db: Session, chat_ids: list[str]) -> set[str]:
  """The chats among these that ``activation_barrier_wait_id`` holds, in one read."""
  if not chat_ids:
    return set()
  return {chat_id for (chat_id,) in db.query(models.ChatWait.chat_id).filter(
    models.ChatWait.chat_id.in_(list(chat_ids)), *_activation_barrier_criteria(),
  ).distinct()}


def _activation_barrier_criteria() -> tuple:
  return (
    models.ChatWait.kind == ACTIVATION_WAIT_KIND,
    models.ChatWait.status.in_(("armed", "met", "expired", "failed")),
    models.ChatWait.action_approved_at.isnot(None),
    models.ChatWait.resume_delivered_at.is_(None),
    models.ChatWait.result_disposition.is_(None),
  )


def _persisted_served_tree(row) -> dict | None:
  """The divergence advisory ``activation_wait_verdict`` saved, if any."""
  output = getattr(row, "last_output", None) or ""
  if not output.startswith("{"):
    return None
  try:
    saved = json.loads(output)
  except ValueError:
    return None
  return saved.get("served_tree") if isinstance(saved, dict) else None


def refused_restart_output(refusal: RestartSourceInvalid) -> str:
  """What a wait saves as ``last_output`` when its accepted restart was then
  refused before anything stopped (``restart_refusal`` reads it back)."""
  return json.dumps({"restart_refused": {
    "reason": refusal.detail.get("reason"), "message": str(refusal),
  }}, sort_keys=True, ensure_ascii=True)


def restart_refusal(row: models.ChatWait) -> dict | None:
  """Why the restart this wait was approved for never started: its fixed
  ``reason`` code, when the refusal has one, and the refusal's ``message``."""
  output = getattr(row, "last_output", None) or ""
  if not output.startswith("{"):
    return None
  try:
    saved = json.loads(output)
  except ValueError:
    return None
  return saved.get("restart_refused") if isinstance(saved, dict) else None


def activation_notice(row: models.ChatWait, outcome: str) -> str:
  refusal = restart_refusal(row)
  if refusal:
    outcome = "refused"
  requirement = row.condition_json if isinstance(row.condition_json, dict) else {}
  served_tree = _persisted_served_tree(row) if outcome == "met" else None
  body = json_block_data({
    "wait_id": row.id,
    "outcome": outcome,
    "required_paths": sorted(requirement.get("paths") or []),
    "declaring_run_id": row.created_by_run_id,
    "root_run_id": row.root_run_id,
    "goal_id": row.goal_id,
    **({"served_tree": served_tree} if served_tree else {}),
    **({"refusal": refusal} if refusal else {}),
  }, sort_keys=True, ensure_ascii=True)
  if outcome == "met":
    lead = (
      "Möbius restarted and reached a ready server. Continue the interrupted "
      "work now, verify whether its changes are active, then handle later "
      "queued owner messages."
    )
    if served_tree:
      lead += f" Warning: {served_tree['advisory']}"
  elif refusal:
    lead = (
      "Möbius did not restart. The owner's Restart now was accepted, but the "
      "last check before the restart refused it, so nothing was stopped or "
      "changed. Tell the owner why in plain words (the refusal below), resolve "
      "it, and request a fresh restart only if one is still required, before "
      "later queued work."
    )
  else:
    lead = (
      "Möbius restarted but did not confirm a ready server. Inspect the "
      "current source and running state, report the concrete uncertainty, and "
      "request a fresh restart only if one is still required, before later "
      "queued work."
    )
  return f"{lead}\n<platform_activation>{body}</platform_activation>"


def project_restart_observations(
  db: Session, chat_id: str, messages: list[dict],
) -> list[dict]:
  """Show ready-boot evidence even while continuation admission is held.

  Observation is not action authority or proof that source changes loaded.
  Derive it from the exact linked wait without rewriting saved questions,
  answers, or restart permissions. Historical receipts survive a later reply
  or cancellation, while their continuation state stays honest.
  """
  cards = [
    block
    for message in messages
    for block in message.get("blocks") or []
    if isinstance(block, dict)
    and block.get("type") == "question"
    and isinstance(block.get("platform_action"), dict)
    and block["platform_action"].get("type") == "restart"
    and isinstance(block["platform_action"].get("wait_id"), str)
  ]
  if not cards:
    return messages
  waits = {row.id: row for row in db.query(models.ChatWait).filter(
    models.ChatWait.chat_id == chat_id,
    models.ChatWait.id.in_({card["platform_action"]["wait_id"] for card in cards}),
    models.ChatWait.kind == ACTIVATION_WAIT_KIND,
    models.ChatWait.met_at.isnot(None),
  ).all()}
  if not waits:
    return messages

  observations = {}
  for card in cards:
    action = card["platform_action"]
    row = waits.get(action["wait_id"])
    if (row is None or row.linked_question_id != card.get("question_id")
        or row.condition_json != action.get("requirement")):
      continue
    continuation = (
      "delivered" if row.resume_delivered_at is not None
      else "cancelled" if row.status == "cancelled" or row.result_disposition == "retired_by_goal_outcome"
      else "pending"
    )
    observations[id(card)] = {
      "observed_at": row.met_at.isoformat() + "Z",
      "continuation": continuation,
    }
  if not observations:
    return messages
  return [
    {**message, "blocks": [
      {**block, "platform_action": {
        **block["platform_action"], "observation": observations[id(block)],
      }} if id(block) in observations else block
      for block in message.get("blocks") or []
    ]} if any(id(block) in observations for block in message.get("blocks") or [])
    else message
    for message in messages
  ]
