"""What a restart request shows the owner, derived only by the platform.

A restart request's exact action is bound to the boot current at the turn end
that shows it (`restart_requirement`, the requirement of its one activation
wait, `owner_input_requests.stage_turn_end_show`), and its wording is derived from
that requirement (`restart_prompt`). Building it never grants anything: the
action is derived here, never supplied by the agent.
"""

from __future__ import annotations

from app import models


def unshowable_reason(row: models.OwnerInputRequest) -> str | None:
  """Why this open request can no longer be shown as asked, or None.

  A restart needs a restart-loadable boot to bind to; such a request is
  withdrawn with this reason, never silently dropped. An edit mode request
  asks for nothing once the switch is on. (An approval whose claim this chat
  no longer holds was already withdrawn when the claim changed,
  `agent_work_claims._stage_settle`.)
  """
  from app import owner_input_requests as requests, platform_edit_mode, restart_ledger

  kind = requests.request_kind(row)
  if kind == requests.RESTART and not restart_ledger.current_boot_id():
    return "Möbius is not running a restart-loadable platform boot"
  if kind == requests.EDIT_MODE and platform_edit_mode.agent_may_change_mobius():
    return "Changing Möbius itself is already on"
  return None


def restart_requirement(run_id: str, source_boot_id: str) -> dict:
  """The activation requirement of a restart shown by this run on this boot.

  It names the boot current now and the paths a restart would load, and the
  action id binds it to this run and boot (`restart_condition_id`).
  ``unsaved_edits`` and ``paths`` are display-only, and ``committed_head`` is
  advisory (``platform_restart.served_tree_divergence``); all three are read
  once here because they need git.
  """
  from app.platform_restart import (
    CONDITION_VERSION,
    committed_platform_head,
    pending_restart_paths,
    restart_condition_id,
    uncommitted_restart_paths,
  )

  return {
    "version": CONDITION_VERSION,
    "source_boot_id": source_boot_id,
    "action_id": restart_condition_id(source_boot_id, run_id),
    "paths": pending_restart_paths(),
    "unsaved_edits": bool(uncommitted_restart_paths()),
    "committed_head": committed_platform_head(),
  }


def restart_prompt(requirement: dict | None) -> str:
  """What a restart request asks the owner.

  It says what a restart does, not which files it loads: the list is noise to
  the owner. Unsaved edits are still disclosed, because they may be another
  chat's unfinished work going live.
  """
  requirement = requirement if isinstance(requirement, dict) else {}
  question = (
    "Restart Möbius to load platform changes?"
    if requirement.get("paths") else "Restart Möbius now?"
  )
  if requirement.get("unsaved_edits"):
    question += (
      " It also loads unsaved edits, which may be another chat's "
      "unfinished work."
    )
  return question + " This interrupts active turns for tens of seconds."
