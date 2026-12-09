"""Hermetic proof that an allow rule skips the per-call permission round trip.

Drives the bundled Claude Code CLI against the scripted fake Messages API of
``test_claude_hook_fail_closed_e2e`` (no real model or credential): the model
asks for one Bash call. With Bash named in ``allowed_tools`` (as the runner's
``_CLAUDE_AUTO_ALLOWED_TOOLS`` does) the CLI runs it without calling
``can_use_tool``; without the rule it asks. Either way the one PostToolUse
callback still runs and its added context reaches the model, and a disallowed
tool stays refused despite an allow rule.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from tests.test_claude_hook_fail_closed_e2e import BashProbeAPI, PROBE_SYS
from tests.test_claude_subagent_hook_stop_e2e import CLI, _system_text, scrub_env

NOTE = "PROBE-AFTER-TOOL-NOTE"


class _OneBashCallAPI(BashProbeAPI):
  """Ends the turn once any tool result came back.

  The CLI may deliver a hook's added context as its own user message after
  the tool result, so the result is not always in the last message.
  """

  def respond(self, body):
    if PROBE_SYS not in _system_text(body):
      return "aux", [{"type": "text", "text": "OK"}]
    for message in body.get("messages") or []:
      content = message.get("content")
      if isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
      ):
        self.seen_after_tool = json.dumps(body.get("messages"))
        return "probe", [{"type": "text", "text": "DONE"}]
    return super().respond(body)


@pytest.fixture
def fake_api(tmp_path):
  marker = tmp_path / "ran"
  fake = _OneBashCallAPI(f"touch {marker}").start()
  fake.marker = marker
  yield fake
  fake.stop()


async def _run(
  tmp_path, monkeypatch, fake_api, *, allowed: list[str], disallowed=(), pre_tool_deny=False,
):
  from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, HookMatcher
  from claude_agent_sdk.types import PermissionResultAllow

  cwd = scrub_env(monkeypatch, tmp_path, fake_api.url)
  asked: list[str] = []
  after_tool: list[str] = []

  async def can_use_tool(name, tool_input, context):
    asked.append(name)
    return PermissionResultAllow(updated_input=tool_input)

  async def after_tool_hook(hook_input, tool_use_id, context):
    after_tool.append(hook_input.get("tool_name"))
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PostToolUse", "additionalContext": NOTE,
    }}

  async def deny_before_tool(hook_input, tool_use_id, context):
    return {"continue_": True, "hookSpecificOutput": {
      "hookEventName": "PreToolUse", "permissionDecision": "deny",
      "permissionDecisionReason": "Say what you found before the card.",
    }}

  hooks = {"PostToolUse": [HookMatcher(matcher=None, hooks=[after_tool_hook])]}
  if pre_tool_deny:
    hooks["PreToolUse"] = [HookMatcher(matcher="Bash", hooks=[deny_before_tool])]
  options = ClaudeAgentOptions(
    system_prompt=PROBE_SYS, cwd=str(cwd), cli_path=str(CLI),
    permission_mode="default", can_use_tool=can_use_tool, model="claude-fake",
    allowed_tools=allowed, disallowed_tools=list(disallowed),
    hooks=hooks,
  )

  async def run():
    async with ClaudeSDKClient(options) as client:
      await client.query("Run the probe.")
      async for _message in client.receive_response():
        pass

  await asyncio.wait_for(run(), timeout=90)
  return asked, after_tool


@pytest.mark.asyncio
async def test_allow_rule_skips_permission_callback_and_keeps_after_tool_hook(
  tmp_path, monkeypatch, fake_api,
):
  asked, after_tool = await _run(tmp_path, monkeypatch, fake_api, allowed=["Bash"])
  assert fake_api.marker.exists()
  assert asked == []
  assert after_tool == ["Bash"]
  assert NOTE in fake_api.seen_after_tool


@pytest.mark.asyncio
async def test_without_allow_rule_the_cli_still_asks(tmp_path, monkeypatch, fake_api):
  asked, after_tool = await _run(tmp_path, monkeypatch, fake_api, allowed=[])
  assert fake_api.marker.exists()
  assert asked == ["Bash"]
  assert after_tool == ["Bash"]


@pytest.mark.asyncio
async def test_disallowed_tool_stays_refused_despite_an_allow_rule(
  tmp_path, monkeypatch, fake_api,
):
  asked, after_tool = await _run(
    tmp_path, monkeypatch, fake_api, allowed=["Bash"], disallowed=["Bash"],
  )
  assert not fake_api.marker.exists()
  assert asked == [] and after_tool == []


@pytest.mark.asyncio
async def test_pre_tool_use_denial_still_wins_over_an_allow_rule(
  tmp_path, monkeypatch, fake_api,
):
  """The visible-answer check before a card keeps its veto on allowed tools."""
  asked, after_tool = await _run(
    tmp_path, monkeypatch, fake_api, allowed=["Bash"], pre_tool_deny=True,
  )
  assert not fake_api.marker.exists()
  assert asked == [] and after_tool == []
  assert "Say what you found before the card." in fake_api.seen_after_tool
