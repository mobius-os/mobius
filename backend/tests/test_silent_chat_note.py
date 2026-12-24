"""Chat-note blocks, the one way an agent saves its chat note: grammar,
hiding, application, reporting, and who is told how."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app import models, transcript_rows
from app.broadcast import ChatBroadcast
from app.chat_continuity import note_path
from app.chat_event_sink import ChatEventSink
from app.chat_notes import extract_full_digest, extract_section
from app.chat_writer import StartTurn, get_writer
from app.config import get_settings
from app.silent_chat_note import (
  BLOCK_RULE, END, FIELD_RULES, INSTRUCTION, START, split_notes, turn_context,
)


def _block(body: str) -> str:
  return f"{START}\n{body}\n{END}\n"


NOTE = _block(json.dumps({"digest_entry": "Fixed the cursor.", "chat_summary": "Sync works."}))


# --- grammar ------------------------------------------------------------------


def test_a_block_is_removed_and_its_fields_parsed():
  split = split_notes(f"Done.\n{NOTE}", final=True)
  assert split.visible == "Done.\n"
  assert [b.fields for b in split.blocks] == [
    {"digest_entry": "Fixed the cursor.", "chat_summary": "Sync works."},
  ]


@pytest.mark.parametrize("text", [
  f"Done, all green.\n{NOTE}",
  f"Intro\n  {START}\n{{\"title\": \"T\"}}\n{END}\nAfter.",
  f"Intro [link](x) and [[wiki]] text.\n  {START}  \n{{\"title\": \"T\"}}\n{END}",
  f"a\n```\n{START}\n```\nthen\n{NOTE}tail [[mob",
])
def test_streamed_text_never_shows_a_block_and_only_grows(text):
  final = split_notes(text, final=True).visible
  shown = ""
  for cut in range(len(text) + 1):
    visible = split_notes(text[:cut], final=False).visible
    assert visible.startswith(shown), (cut, visible, shown)
    # The block body never reaches the screen, even half-streamed.
    assert "cursor" not in visible and '"title"' not in visible
    shown = visible
  assert final.startswith(shown)


@pytest.mark.parametrize("body, reason", [
  ("{not json", "not valid JSON"),
  ('["a"]', "not a JSON object"),
  ('{"summary": "old name"}', "unknown field"),
  ('{"title": 3}', "must be a string"),
  ('{"digest_entry": "  "}', "no non-empty field"),
  ('{"title": "...", "digest_entry": "Real."}', "placeholder"),
])
def test_malformed_bodies_are_hidden_and_named(body, reason):
  split = split_notes(f"x\n{_block(body)}", final=True)
  assert split.visible == "x\n"
  [block] = split.blocks
  assert block.fields is None and reason in block.error and block.body.strip() == body


def test_fields_written_as_several_objects_are_read_as_one_note():
  body = '{"digest_entry": "Found three files."}\n{"title": "Probe", "chat_summary": "A probe."}'
  [block] = split_notes(f"x\n{_block(body)}", final=True).blocks
  assert block.error is None
  assert block.fields == {
    "digest_entry": "Found three files.", "title": "Probe", "chat_summary": "A probe.",
  }


@pytest.mark.parametrize("body, reason", [
  ('{"title": "A"}\n{"title": "B"}', "given twice"),
  ('{"title": "A"} trailing words', "not valid JSON"),
  ('{"title": "A"}\n["b"]', "not a JSON object"),
  ("   ", "not valid JSON"),
])
def test_several_objects_that_do_not_make_one_note_are_refused(body, reason):
  [block] = split_notes(f"x\n{_block(body)}", final=True).blocks
  assert block.fields is None and reason in block.error


def test_an_unterminated_block_is_malformed_only_once_the_text_is_final():
  text = f"x\n{START}\n{{\"title\": \"T\"}}\n"
  assert split_notes(text, final=False).blocks == []
  [block] = split_notes(text, final=True).blocks
  assert "end marker is missing" in block.error
  assert split_notes(text, final=True).visible == "x\n"


def test_several_blocks_are_each_kept_in_order():
  one, two = (_block(json.dumps({"digest_entry": d})) for d in ("one", "two"))
  text = f"{one}mid\n{two}"
  split = split_notes(text, final=True)
  assert split.visible == "mid\n"
  assert [b.fields["digest_entry"] for b in split.blocks] == ["one", "two"]


@pytest.mark.parametrize("fence", ["```", "~~~", "````md"])
def test_a_block_quoted_in_a_code_fence_is_shown_and_not_saved(fence):
  closer = fence.rstrip("md")
  text = f"Example:\n{fence}\n{NOTE}{closer}\nAfter.\n"
  split = split_notes(text, final=True)
  # Shown as written and reported, so a save meant this way is not lost.
  assert split.visible == text
  assert [(b.fields, b.shown) for b in split.blocks] == [(None, True)]
  # A real block after the fence closes still counts.
  split = split_notes(text + NOTE, final=True)
  assert split.visible == text and [b.shown for b in split.blocks] == [True, False]


def test_a_one_line_code_span_does_not_open_a_fence():
  text = f"```x```\n{NOTE}"
  split = split_notes(text, final=True)
  assert split.visible == "```x```\n" and split.blocks[0].fields is not None


@pytest.mark.parametrize("text", [
  f"Write {START} then the body.\n",
  f"Inline `{START}` code.\n",
  f"> {START}\n> {{\"title\": \"x\"}}\n> {END}\n",
  f"{START} and more on the line\n",
  "[[mobius:chat-notes]]\n",
])
def test_marker_text_in_prose_is_shown_and_reported(text):
  split = split_notes(text, final=True)
  assert split.visible == text
  assert all(b.shown and b.fields is None for b in split.blocks)
  assert len(split.blocks) == (START in text)


def test_the_instruction_shows_one_block_whose_example_is_never_saved():
  [block] = split_notes(INSTRUCTION, final=True).blocks
  assert block.fields is None and "placeholder" in block.error
  assert "tool" in INSTRUCTION and "checkpoint_chat" not in INSTRUCTION
  assert INSTRUCTION.startswith("Save this chat's note by writing this block in your reply text")
  assert INSTRUCTION.endswith(BLOCK_RULE)
  assert "costs no tool call" in INSTRUCTION and "hides it from the owner" in INSTRUCTION
  assert "is shown as written and not saved" in INSTRUCTION
  assert "include only the fields that changed" in INSTRUCTION
  assert "write it in the text before that step" in INSTRUCTION


def test_the_field_rules_keep_the_journal_sparse_and_never_a_recovery_copy():
  assert "only when something worth keeping happens" in FIELD_RULES
  assert "Most turns need none" in FIELD_RULES
  assert "never a recovery copy" in FIELD_RULES
  assert "any standing instructions the owner gave for this chat" in FIELD_RULES


def test_a_turn_is_told_how_only_when_its_prompt_does_not_say(tmp_path):
  data_dir = str(tmp_path)
  # A chat started after this change carries the instruction in its prompt.
  assert turn_context(data_dir, "c", "r", system_prompt=f"core\n{INSTRUCTION}") == ""
  # One whose prompt snapshot predates it, or a custom prompt, gets it per turn.
  old = "Keep this chat's note current with `checkpoint_chat`."
  told = f"{INSTRUCTION} {FIELD_RULES}"
  assert turn_context(data_dir, "c", "r", system_prompt=old) == told
  assert turn_context(data_dir, "c", "r", system_prompt="Be terse.") == told


# --- sink and turn -------------------------------------------------------------


class _Recorder(ChatBroadcast):
  def __init__(self, chat_id):
    super().__init__(chat_id)
    self.sent = []

  def publish(self, event):
    self.sent.append(dict(event))
    return super().publish(event)


def _start(chat, run_id):
  get_writer().submit(StartTurn(
    chat_id=chat.id, run_token=run_id,
    user_msg={"role": "user", "content": "continue", "ts": 10},
    title_source="continue",
  )).result(timeout=5)


def _sink(chat, run_id, *, on=True, provider="claude"):
  bc = _Recorder(chat.id)
  return bc, ChatEventSink(bc, chat.id, run_token=run_id, provider_id=provider,
                           silent_chat_note=on)


def _chunks(text, size=5):
  return [text[i:i + size] for i in range(0, len(text), size)]


def _shown_text(bc):
  return "".join(e["content"] for e in bc.sent if e.get("type") == "text")


def _saved_text(db, chat):
  db.expire_all()
  rows = list(transcript_rows.history(db.get(models.Chat, chat.id)))
  return "".join(
    block.get("content", "") for row in rows if row.get("role") == "assistant"
    for block in row.get("blocks", []) if block.get("type") == "text"
  )


def _note(chat):
  path = note_path(get_settings().data_dir, chat.id)
  return path.read_text(encoding="utf-8") if path.exists() else ""


def _runs_logged(chat):
  from app.activity import read_events
  now = datetime.now(UTC)
  return [e for e in read_events(now - timedelta(hours=1), now + timedelta(hours=1))
          if e.get("ev") == "silent_chat_note" and e.get("chat_id") == chat.id]


REPLY = f"All done, tests pass.\n{NOTE}"


@pytest.mark.asyncio
async def test_claude_shaped_stream_saves_the_note_and_hides_it(chat, db):
  _start(chat, "silent-claude")
  bc, sink = _sink(chat, "silent-claude")
  for piece in _chunks(REPLY):
    sink.publish({"type": "text", "content": piece, "text_item_id": "msg_1:0"})
  sink.publish({"type": "text_final", "content": REPLY, "text_item_id": "msg_1:0"})
  await sink.finalize()

  assert START not in _shown_text(bc) and "cursor" not in _shown_text(bc)
  assert all(START not in e.get("content", "") for e in bc.sent if e.get("type") == "text_final")
  assert _saved_text(db, chat) == "All done, tests pass.\n"
  note = _note(chat)
  assert "Fixed the cursor." in extract_full_digest(note)
  assert extract_section(note, "Summary") == "Sync works."
  [logged] = _runs_logged(chat)
  assert logged["applied"] == 1 and logged["failures"] == []
  assert logged["run_id"] == "silent-claude"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["codex", "mobius"])
async def test_codex_shaped_stream_saves_the_note_and_hides_it(chat, db, provider):
  # The Möbius provider runs through the Codex runner, so its events have
  # this same shape.
  _start(chat, "silent-codex")
  bc, sink = _sink(chat, "silent-codex", provider=provider)
  sink.publish({"type": "tool_start", "tool": "Bash", "input": "ls", "tool_use_id": "t1"})
  sink.publish({"type": "tool_end", "tool_use_id": "t1"})
  sink.publish({"type": "text_boundary"})
  for piece in _chunks(REPLY, 3):
    sink.publish({"type": "text", "content": piece, "text_item_id": "item_7"})
  sink.publish({"type": "text_final", "content": REPLY, "text_item_id": "item_7"})
  await sink.finalize()

  assert START not in _shown_text(bc)
  assert _saved_text(db, chat) == "All done, tests pass.\n"
  assert extract_full_digest(_note(chat)).count("Fixed the cursor.") == 1
  [logged] = _runs_logged(chat)
  assert logged["applied"] == 1 and logged["provider"] == provider


@pytest.mark.asyncio
async def test_a_stream_without_a_final_item_is_settled_at_finalize(chat, db):
  _start(chat, "silent-anon")
  bc, sink = _sink(chat, "silent-anon")
  for piece in _chunks(REPLY + "[[not a marker"):
    sink.publish({"type": "text", "content": piece})
  await sink.finalize()
  assert _saved_text(db, chat) == "All done, tests pass.\n[[not a marker"
  assert _shown_text(bc) == "All done, tests pass.\n[[not a marker"
  assert "Fixed the cursor." in extract_full_digest(_note(chat))


@pytest.mark.asyncio
async def test_a_failed_block_is_reported_once_at_the_next_turn(chat, db):
  _start(chat, "silent-bad")
  bc, sink = _sink(chat, "silent-bad")
  text = f"Done.\n{_block('{bad')}{_block(json.dumps({'title': 'x' * 300}))}"
  sink.publish({"type": "text_final", "content": text, "text_item_id": "m"})
  await sink.finalize()
  assert _saved_text(db, chat) == "Done.\n"
  assert "{bad" not in _shown_text(bc) and START not in _shown_text(bc)
  [logged] = _runs_logged(chat)
  assert logged["applied"] == 0
  assert [f["outcome"] for f in logged["failures"]] == ["malformed", "refused"]
  assert "title" in logged["failures"][1]["reason"]

  data_dir = get_settings().data_dir
  first = turn_context(data_dir, chat.id, "next-run", system_prompt=INSTRUCTION)
  assert "NOT saved" in first and "not valid JSON" in first and "title" in first
  assert "Write each update you meant to save again in a new block" in first
  assert "checkpoint_chat" not in first and INSTRUCTION not in first
  # A retry of the same run's context still carries it; a later run does not.
  assert "NOT saved" in turn_context(data_dir, chat.id, "next-run", system_prompt=INSTRUCTION)
  assert turn_context(data_dir, chat.id, "run-after", system_prompt=INSTRUCTION) == ""


@pytest.mark.asyncio
async def test_a_block_from_a_run_that_is_no_longer_live_is_refused(chat, db):
  _start(chat, "silent-live")
  _bc, sink = _sink(chat, "silent-stale")
  sink.publish({"type": "text_final", "content": REPLY, "text_item_id": "m"})
  await sink.finalize()
  assert "Fixed the cursor." not in _note(chat)
  [logged] = _runs_logged(chat)
  assert logged["failures"][0]["outcome"] == "refused"
  assert "can no longer save this chat" in logged["failures"][0]["reason"]


@pytest.mark.asyncio
async def test_blocks_outside_the_assistant_text_do_nothing(chat, db):
  _start(chat, "silent-tool")
  bc, sink = _sink(chat, "silent-tool")
  sink.publish({"type": "tool_start", "tool": "Bash", "input": "cat note", "tool_use_id": "t1"})
  sink.publish({"type": "tool_output", "content": NOTE, "tool_use_id": "t1",
                "output_complete": True})
  sink.publish({"type": "tool_end", "tool_use_id": "t1"})
  sink.publish({"type": "text_final", "content": f"Quoted:\n```\n{NOTE}```\n", "text_item_id": "m"})
  await sink.finalize()
  assert "Fixed the cursor." not in _note(chat)
  assert any(e.get("type") == "tool_output" and START in e.get("content", "") for e in bc.sent)
  assert START in _saved_text(db, chat)
  assert _runs_logged(chat)[0]["applied"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["claude", "codex", "mobius"])
async def test_a_block_before_a_tool_call_is_saved_once_its_text_completes(chat, db, provider):
  """An early save (before a handoff, restart request or risky step) is a
  block in the text before that call: it is saved once that text item is
  complete, while the turn is still running, and never again at its end."""
  run_id = f"silent-early-{provider}"
  _start(chat, run_id)
  bc, sink = _sink(chat, run_id, provider=provider)
  early = f"Saving before the restart.\n{NOTE}"
  for piece in _chunks(early):
    sink.publish({"type": "text", "content": piece, "text_item_id": "a"})
  sink.publish({"type": "text_final", "content": early, "text_item_id": "a"})
  await sink._note_last  # the save the text item started, not finalize
  assert "Fixed the cursor." in extract_full_digest(_note(chat))
  sink.publish({"type": "tool_start", "tool": "mcp__mobius_control__owner_input",
                "input": "", "tool_use_id": "t1"})
  sink.publish({"type": "tool_end", "tool_use_id": "t1"})
  sink.publish({"type": "text_boundary"})
  sink.publish({"type": "text_final", "content": "Restart requested.", "text_item_id": "b"})
  await sink.finalize()
  assert extract_full_digest(_note(chat)).count("Fixed the cursor.") == 1
  assert START not in _shown_text(bc)
  assert _saved_text(db, chat) == "Saving before the restart.\nRestart requested."
  [logged] = _runs_logged(chat)
  assert logged["applied"] == 1 and logged["failures"] == []


@pytest.mark.asyncio
async def test_a_turn_that_ends_on_a_tool_call_keeps_its_earlier_block(chat, db):
  """No closing text: the block written earlier in the turn is still saved,
  including one whose text item never got its final event."""
  _start(chat, "silent-tool-last")
  bc, sink = _sink(chat, "silent-tool-last")
  for piece in _chunks(f"Working.\n{NOTE}"):
    sink.publish({"type": "text", "content": piece, "text_item_id": "a"})
  sink.publish({"type": "tool_start", "tool": "Bash", "input": "make", "tool_use_id": "t1"})
  sink.publish({"type": "tool_end", "tool_use_id": "t1"})
  await sink.finalize()
  assert "Fixed the cursor." in extract_full_digest(_note(chat))
  assert START not in _shown_text(bc) and _saved_text(db, chat) == "Working.\n"
  assert _runs_logged(chat)[0]["applied"] == 1


@pytest.mark.asyncio
async def test_a_first_turn_block_names_the_chat_unless_the_owner_did(chat, db):
  _start(chat, "silent-title")
  _bc, sink = _sink(chat, "silent-title")
  text = f"Hi.\n{_block(json.dumps({'title': 'Cursor sync fix'}))}"
  sink.publish({"type": "text_final", "content": text, "text_item_id": "m"})
  await sink.finalize()
  db.expire_all()
  assert db.get(models.Chat, chat.id).title == "Cursor sync fix"

  row = db.get(models.Chat, chat.id)
  row.title, row.title_locked = "Owner's name", True
  db.commit()
  _start(chat, "silent-title-2")
  _bc, sink = _sink(chat, "silent-title-2")
  sink.publish({"type": "text_final", "content": text, "text_item_id": "m2"})
  await sink.finalize()
  db.expire_all()
  assert db.get(models.Chat, chat.id).title == "Owner's name"


def test_a_helper_is_told_how_and_a_room_agent_is_not():
  from app.delegations import RunPolicy
  policy = RunPolicy("d1", None, "codex", None, None, "/data")
  assert INSTRUCTION in policy.system_prompt
  assert policy.system_prompt.startswith(policy.task_prompt)
  # A confined app room adds only the task framing: it keeps no chat note.
  assert START not in policy.task_prompt


@pytest.mark.asyncio
async def test_an_abandoned_codex_item_saves_nothing_and_a_report_is_stripped(chat, db):
  _start(chat, "silent-abandon")
  _bc, sink = _sink(chat, "silent-abandon", provider="codex")
  for piece in _chunks(REPLY):
    sink.publish({"type": "text", "content": piece, "text_item_id": "old"})
  sink.publish({"type": "text_boundary", "replace_text_item_id": "old"})
  sink.publish({"type": "text_final", "content": "Fresh.", "text_item_id": "new"})
  sink.publish({"type": "assistant_result", "content": REPLY})
  assert sink._assistant_result[1] == "All done, tests pass.\n"
  await sink.finalize()
  assert "Fixed the cursor." not in _note(chat)
  assert _runs_logged(chat)[0]["applied"] == 0


@pytest.mark.asyncio
async def test_a_sink_that_keeps_no_note_passes_text_through(chat, db):
  # A confined app agent keeps no chat note and is never told about blocks.
  _start(chat, "silent-off")
  bc, sink = _sink(chat, "silent-off", on=False)
  for piece in _chunks(REPLY):
    sink.publish({"type": "text", "content": piece, "text_item_id": "m"})
  sink.publish({"type": "text_final", "content": REPLY, "text_item_id": "m"})
  await sink.finalize()
  assert _shown_text(bc) == REPLY
  assert _saved_text(db, chat) == REPLY
  assert "Fixed the cursor." not in _note(chat)
  assert _runs_logged(chat) == []


# --- whole turn, both providers ------------------------------------------------


class _Provider:
  def __init__(self, name):
    self.name = name
    if name == "Möbius":
      # The Möbius provider runs on the Codex runtime and admits a turn only
      # with a declared model.
      self.runtime_kind = "codex_sdk"
      self.declaration = {"models": [{"id": "m"}]}

  def measured_run_accounting(self, cost_usd, usage_metrics):
    return cost_usd, usage_metrics

  def check_auth(self, _data_dir):
    return None

  async def ensure_auth(self, _data_dir):
    return None

  def build_env(self, **_kwargs):
    return {}

  def resolve_selection(self, model, effort):
    return model or "m", effort


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["current", "predates"])
@pytest.mark.parametrize(("provider_id", "provider_name"), (
  ("codex", "Codex"), ("claude", "Claude Code"), ("mobius", "Möbius"),
))
async def test_every_provider_turn_saves_and_hides_the_block(
  monkeypatch, db, provider_id, provider_name, prompt,
):
  """A chat started now reads the instruction in its prompt; one whose prompt
  snapshot predates it (and names a tool that no longer exists) is told with
  the turn. Either way the sink saves the block and hides it."""
  import hashlib
  from app import chat as chat_mod, chat_queue, schemas
  from app.broadcast import create_broadcast
  from app.chat_writer import create_chat

  chat_id = f"silent-turn-{provider_id}-{prompt}"
  db.add(models.Owner(username="owner", hashed_password="unused", provider=provider_id))
  row = create_chat(id=chat_id, title="t", messages=[], provider=provider_id,
                    session_id="existing-session")
  if prompt == "predates":
    old = "Keep this chat's note current with `checkpoint_chat`."
    digest = hashlib.sha256(old.encode("utf-8")).hexdigest()
    db.add(models.SystemPromptSnapshot(id=digest, content=old))
    row.system_prompt_snapshot_id = digest
  db.add(row)
  db.commit()
  seen = {}

  async def fake_runner(**kwargs):
    seen["prompt"] = kwargs["user_message"]
    seen["system"] = kwargs.get("system_prompt") or kwargs.get("skill_text")
    sink = kwargs["bc"]
    for piece in _chunks(REPLY):
      sink.publish({"type": "text", "content": piece, "text_item_id": "i1"})
    sink.publish({"type": "text_final", "content": REPLY, "text_item_id": "i1"})
    return {"session_id": "existing-session", "cost_usd": 0.0, "error": None}

  async def fake_complete_turn(**kwargs):
    await kwargs["sink"].finalize()
    kwargs["db"].close()
    return chat_queue.TerminalDisposition.EMPTY_TERMINAL_CLEARED

  async def no_metrics(**_kwargs):
    return None

  async def no_models(*_args, **_kwargs):
    return None

  monkeypatch.setattr(chat_mod, "registered_provider", lambda _p: _Provider(provider_name))
  monkeypatch.setattr(chat_mod, "_complete_turn", fake_complete_turn)
  monkeypatch.setattr(chat_mod, "_record_run_metrics", no_metrics)
  from app import providers
  monkeypatch.setattr(providers, "_fetch_model_entries", no_models)
  if provider_id in ("codex", "mobius"):
    from app import codex_sdk_runner
    monkeypatch.setattr(codex_sdk_runner, "run_codex_sdk_turn", fake_runner)
  else:
    from app import claude_sdk_runner
    monkeypatch.setattr(claude_sdk_runner, "run_claude_sdk_turn", fake_runner)
    monkeypatch.setattr(claude_sdk_runner, "_resumable", lambda *_a, **_k: True)

  create_broadcast(chat_id)
  run_token = f"rt-{chat_id}"
  get_writer().submit(StartTurn(
    chat_id=chat_id, run_token=run_token,
    user_msg={"role": "user", "content": "hello", "ts": 1, "cid": f"m-{chat_id}"},
    title_source="hello", default_provider=provider_id,
  )).result(timeout=5)
  await chat_mod._run_chat_impl(
    messages=[schemas.ChatMessage(role="user", content="hello")],
    chat_id=chat_id, session_id="existing-session", provider_id=provider_id,
    run_token=run_token,
  )

  chat = db.get(models.Chat, chat_id)
  assert (BLOCK_RULE in seen["system"]) is (prompt == "current")
  assert (INSTRUCTION in seen["prompt"]) is (prompt == "predates")
  assert START not in _saved_text(db, chat)
  assert "Fixed the cursor." in _note(chat)


@pytest.mark.asyncio
async def test_text_after_an_indented_marker_survives_an_item_with_no_final(chat, db):
  _start(chat, "silent-indent")
  bc, sink = _sink(chat, "silent-indent")
  text = f"Intro\n  {START}\n{{\"digest_entry\": \"Indented.\"}}\n{END}\nAfter."
  for piece in _chunks(text, size=1):
    sink.publish({"type": "text", "content": piece, "text_item_id": "i"})
  await sink.finalize()
  assert _shown_text(bc) == "Intro\nAfter."
  assert _saved_text(db, chat) == "Intro\nAfter."
  assert "Indented." in extract_full_digest(_note(chat))


@pytest.mark.asyncio
async def test_a_fenced_block_is_shown_and_reported_at_the_next_turn(chat, db):
  _start(chat, "silent-fenced")
  _bc, sink = _sink(chat, "silent-fenced")
  text = f"Done.\n```json\n{NOTE}```\n"
  sink.publish({"type": "text_final", "content": text, "text_item_id": "m"})
  await sink.finalize()
  assert _saved_text(db, chat) == text and "Fixed the cursor." not in _note(chat)
  [logged] = _runs_logged(chat)
  assert [f["outcome"] for f in logged["failures"]] == ["shown"]
  told = turn_context(get_settings().data_dir, chat.id, "next", system_prompt=INSTRUCTION)
  assert "NOT saved" in told and "shown to the owner" in told


@pytest.mark.asyncio
async def test_a_report_that_is_only_a_block_does_not_replace_the_report(chat, db):
  _start(chat, "silent-report")
  _bc, sink = _sink(chat, "silent-report")
  sink.publish({"type": "text_final", "content": "The real report.", "text_item_id": "a"})
  sink.publish({"type": "assistant_result", "content": NOTE})
  assert sink._assistant_result is None
  sink.publish({"type": "assistant_result", "content": f"Report.\n{NOTE}"})
  assert sink._assistant_result[1] == "Report.\n"
  await sink.finalize()


def test_a_claude_helper_keeps_its_report_over_a_later_note_only_message():
  from app.claude_helper_host import HelperReport
  report = HelperReport()
  report.observe_assistant("The real report.", [])
  report.observe_assistant(NOTE, [])
  assert report.candidate == "The real report."


@pytest.mark.asyncio
async def test_a_turn_ended_under_the_chat_lock_does_not_wait_for_its_saves(chat, db):
  import time
  from app import chat_queue
  _start(chat, "silent-locked")
  _bc, sink = _sink(chat, "silent-locked")
  lock = chat_queue.get_transition_lock(chat.id)
  await lock.acquire()
  try:
    sink.publish({"type": "text_final", "content": REPLY, "text_item_id": "m"})
    started = time.monotonic()
    await sink.finalize(transition_lock_held=True)
    assert time.monotonic() - started < 5
  finally:
    lock.release()
  [logged] = _runs_logged(chat)
  assert logged["applied"] == 0
  assert "read the note before writing it again" in logged["failures"][0]["reason"]


@pytest.mark.asyncio
async def test_a_shared_projects_agent_only_names_its_change(chat, db, monkeypatch):
  from app import project_history
  monkeypatch.setattr(project_history, "_titles", {})
  _start(chat, "silent-shared")
  bc = _Recorder(chat.id)
  sink = ChatEventSink(bc, chat.id, run_token="silent-shared", provider_id="claude",
                       silent_chat_note=True, names_change_only=True)
  body = '{"title": "Taken over", "digest_entry": "From a guest.", "project_change": "Added an order form"}'
  sink.publish({"type": "text", "content": f"Done.\n{START}\n{body}\n{END}\n", "text_item_id": "msg_1:0"})
  await sink._settle_silent_notes(transition_lock_held=False)
  assert project_history._titles == {chat.id: "Added an order form"}
  assert _shown_text(bc).strip() == "Done."
  db.expire_all()
  # A member's private chat does not exist for the owner: not among her notes either.
  assert not note_path(get_settings().data_dir, chat.id).exists()
  assert db.get(models.Chat, chat.id).title != "Taken over"
