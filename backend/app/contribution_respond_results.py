"""A Respond result Contribute saved, read the way its Post helper reads it, for a chat approval card.

Contribute's `respond_result.py` saves one prepared answer to a pull request's
review feedback (replies, maybe commits, a new description, screenshots and a
review re-request) under the app's own data folder, with a digest that binds
what the owner reads to what `post` publishes (Contribute's respond-result.md,
"digest"). `post` spends the owner's `respond_post` grant for exactly that
result, digest and chat, recomputes the digest from the file and publishes.

A chat card quotes what goes out, so the platform reads the same file and
recomputes the same digest: the words on the card are then exactly the ones the
helper can post under that digest. Keep ``digest`` in step with the helper's
``compute_digest``.

It writes one thing: on the owner's tick, the same Post decision Contribute's
own Post button saves (``record_approval``). The helper posts only a result the
decision approves, and Contribute's Withdraw and Discard act on that decision,
so a post approved in chat leaves exactly the state a press in Contribute does.
"""

import datetime
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from app import contribution_records

RESULT_VERSION = 1
POINT_KEYS = ("reviewer", "title", "ending", "commit", "answer")
REPLY_KEYS = ("body", "reply_to")
RECEIPT_KEYS = ("push", "replies", "description", "rerequest")
# Only these can be posted: `choosing` waits for the owner's picks, and `posting` or `posted` ended its round.
POSTABLE = ("ready", "failed")
MAX_RESULT_BYTES = 8 * 1024 * 1024
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_SHOT_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,60}\.png")
_SHA256 = re.compile(r"[0-9a-f]{64}")

UNUSABLE = "The prepared response saved for this pull request cannot be posted as it is. Nothing was asked."
CHANGED = "The prepared response changed or was replaced since it was named. Nothing was asked."
NOT_POSTABLE = {
  "choosing": "This prepared response is waiting for the owner's choices, so it cannot be posted yet.",
  "posting": "This prepared response is being posted now. Nothing was asked.",
  "posted": "This prepared response was already posted. Nothing is waiting on the owner.",
}
DISCARDED = "The owner discarded this prepared response in Contribute. Nothing was asked."
DECISION_CHANGED = ("The owner pressed Post, Withdraw or Discard for this prepared response in Contribute after "
                    "the card was shown. Nothing was posted; ask again if it should still go out.")


def slug(repo: str, number: int) -> str:
  owner, name = repo.lower().split("/")
  return f"{owner}__{name}__{number}"


def _bytes(path: Path) -> bytes | None:
  """The file's bytes, None when absent; symlinks and oversized files are never followed."""
  if path.is_symlink() or path.parent.is_symlink():
    raise HTTPException(409, UNUSABLE)
  try:
    with open(path, "rb") as handle:
      raw = handle.read(MAX_RESULT_BYTES + 1)
  except FileNotFoundError:
    return None
  except OSError as exc:
    raise HTTPException(409, UNUSABLE) from exc
  if len(raw) > MAX_RESULT_BYTES:
    raise HTTPException(409, UNUSABLE)
  return raw


def _sha(raw: bytes | None) -> str | None:
  return hashlib.sha256(raw).hexdigest() if raw is not None else None


def _read(path: Path) -> Any:
  """The parsed file, None when absent."""
  raw = _bytes(path)
  if raw is None:
    return None
  try:
    return json.loads(raw.decode("utf-8"))
  except ValueError as exc:
    raise HTTPException(409, UNUSABLE) from exc


def store_root(app_id: int) -> Path:
  """Contribute's own data folder, where its helper keeps respond-results/ and the app respond-decisions/."""
  return contribution_records.records_dir(app_id).parent


def digest(result: dict[str, Any]) -> str:
  """The helper's ``compute_digest``, byte for byte: what the owner approves is what it posts."""
  content = {
    "v": RESULT_VERSION,
    "pr_head": result["pr"]["head_sha"],
    "tip": result["tip_sha"],
    "points": [{key: point[key] for key in POINT_KEYS} for point in result["points"]],
    "replies": [{key: reply[key] for key in REPLY_KEYS} for reply in result["replies"]],
    "description": result["description"],
    "rerequest": result["rerequest"],
    "commits": [commit["sha"] for commit in result["commits"]],
  }
  if result["description"] is not None:
    content["pr_body"] = result["pr"].get("body")
  if result.get("screenshots"):
    content["screenshots"] = [{"name": shot["name"], "sha256": shot["sha256"]} for shot in result["screenshots"]]
  if result.get("choices"):
    content["choices"] = result["choices"]
  text = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
  return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _well_formed(result: Any, repo: str, number: int) -> bool:
  """The helper's own shape check (``shape_problem``), plus the parts a card quotes."""
  if not isinstance(result, dict) or result.get("version") != RESULT_VERSION:
    return False
  pr, receipts = result.get("pr"), result.get("receipts")
  pictures = result.get("screenshots") or []
  replies, commits = result.get("replies"), result.get("commits")
  return bool(
    isinstance(result.get("id"), str) and isinstance(result.get("digest"), str)
    and str(result.get("repo")).lower() == repo.lower() and result.get("number") == number
    and isinstance(pr, dict) and isinstance(pr.get("head_ref"), str) and isinstance(pr.get("head_repo"), str)
    and all(isinstance(sha, str) and _FULL_SHA.fullmatch(sha) for sha in (pr.get("head_sha"), result.get("tip_sha")))
    and isinstance(receipts, dict) and all(key in receipts for key in RECEIPT_KEYS)
    and isinstance(receipts["replies"], list)
    and isinstance(replies, list) and all(isinstance(r, dict) and isinstance(r.get("body"), str) for r in replies)
    and isinstance(commits, list) and all(isinstance(c, dict) and isinstance(c.get("sha"), str) for c in commits)
    and (result.get("description") is None or isinstance(result["description"], str))
    and isinstance(result.get("rerequest"), list) and all(isinstance(login, str) for login in result["rerequest"])
    and isinstance(pictures, list) and all(
      isinstance(shot, dict) and isinstance(shot.get("name"), str) and _SHOT_NAME.fullmatch(shot["name"])
      and isinstance(shot.get("sha256"), str) and _SHA256.fullmatch(shot["sha256"]) for shot in pictures))


def postable(app_id: int, repo: str, number: int, result_id: str, expected_digest: str) -> dict[str, Any]:
  """The saved result, only when it is exactly the one named and the helper could post it now."""
  root = store_root(app_id)
  result = _read(root / "respond-results" / f"{slug(repo, number)}.json")
  if result is None or not _well_formed(result, repo, number):
    raise HTTPException(409, UNUSABLE if result is not None else CHANGED)
  if result["id"] != result_id or result["digest"] != expected_digest:
    raise HTTPException(409, CHANGED)
  try:
    recomputed = digest(result)
  except (KeyError, TypeError, AttributeError) as exc:
    raise HTTPException(409, UNUSABLE) from exc
  if recomputed != expected_digest:
    raise HTTPException(409, CHANGED)
  if result.get("state") not in POSTABLE:
    raise HTTPException(409, NOT_POSTABLE.get(result.get("state"), UNUSABLE))
  decision = _read(root / "respond-decisions" / f"{slug(repo, number)}.json")
  if (isinstance(decision, dict) and decision.get("decision") == "discarded"
      and decision.get("result_id") == result_id and decision.get("digest") == expected_digest):
    raise HTTPException(409, DISCARDED)
  return result


def _decision_path(repo: str, number: int) -> str:
  return f"respond-decisions/{slug(repo, number)}.json"


def decision_sha256(app_id: int, repo: str, number: int) -> str | None:
  """The saved decision's exact bytes, hashed, or None when there is none. A card pins it, so a Discard, Withdraw
  or Post in Contribute after the card was shown voids the tick instead of being overwritten by it."""
  return _sha(_bytes(store_root(app_id) / _decision_path(repo, number)))


async def record_approval(db, app, repo: str, number: int, result_id: str, expected_digest: str,
                          seen_decision: str | None, mint) -> None:
  """Save the owner's Post decision for exactly this result, as Contribute's Post does (respond-store.js
  writeDecision), then ``mint`` the grant, both under the app's storage lock.

  The decision proves nothing on its own (the agent shares this folder); the
  respond_post grant is the owner's proof. Contribute's own Post, Withdraw and
  Discard write this file under the same lock, so the decision must still be
  the one the card saw (``seen_decision``) when it is replaced. The path is
  resolved by the storage route's guard, which refuses a symlink anywhere in
  it. A mint that fails puts the earlier decision back, so no approval without
  a grant is left behind.
  """
  from app import fs_locks
  from app.config import get_settings
  from app.resource_access import recheck_app_identity
  from app.routes.storage import _resolve, check_write_precondition, commit_write, remove_file
  from app.settled import run_settled
  data_dir = get_settings().data_dir
  path = _decision_path(repo, number)
  record = {"version": RESULT_VERSION, "result_id": result_id, "digest": expected_digest, "decision": "approved",
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")}
  async with fs_locks.app_storage_lock(app.id):
    recheck_app_identity(db, app.id, app.token_nonce)
    try:
      target = _resolve(Path(data_dir) / "apps" / str(app.id), path)
    except HTTPException as exc:
      raise HTTPException(409, UNUSABLE) from exc
    earlier = _bytes(target)
    if _sha(earlier) != seen_decision:
      raise HTTPException(409, DECISION_CHANGED)
    before = check_write_precondition(target, None, None)
    target.parent.mkdir(parents=True, exist_ok=True)
    await run_settled(commit_write, data_dir, app.id, path, target, json.dumps(record), "application/json",
                      before_size=before)
    try:
      mint()
    except BaseException:
      try:
        if earlier is None:
          remove_file(data_dir, app.id, path, target)
        else:
          commit_write(data_dir, app.id, path, target, earlier, "application/json",
                       before_size=target.stat().st_size)
      except Exception:  # the mint's own error is the one to report
        pass
      raise
