"""Detached turn Tasks have an owner independent of their awaited Future."""
import asyncio
import gc
import weakref

import pytest
from app import chat_turn_tasks


@pytest.mark.asyncio
async def test_suspended_turn_is_strongly_held_then_released():
  entered = asyncio.Event()
  gate_ref = None
  async def turn():
    nonlocal gate_ref
    gate = asyncio.Future()
    gate_ref = weakref.ref(gate)
    entered.set()
    await gate
  task = chat_turn_tasks.spawn_chat_turn(turn(), chat_id='chat-1')
  ref = weakref.ref(task)
  del task
  await entered.wait()
  gc.collect()
  assert ref() is not None and ref() in chat_turn_tasks._live_turn_tasks
  gate_ref().set_result(None)
  await asyncio.sleep(0)
  await asyncio.sleep(0)  # done callback releases ownership
  assert ref() not in chat_turn_tasks._live_turn_tasks


@pytest.mark.asyncio
async def test_failed_turn_is_observed_logged_and_released(caplog):
  async def turn():
    raise RuntimeError('turn failed')
  task = chat_turn_tasks.spawn_chat_turn(turn(), chat_id='chat-failure')
  ref = weakref.ref(task)
  del task
  await asyncio.sleep(0)
  await asyncio.sleep(0)
  assert ref() not in chat_turn_tasks._live_turn_tasks
  assert 'chat turn failed chat_id=chat-failure' in caplog.text


@pytest.mark.asyncio
async def test_cancellation_is_not_shielded_or_logged_as_failure(caplog):
  gate = asyncio.Future()
  async def turn():
    await gate
  task = chat_turn_tasks.spawn_chat_turn(turn(), chat_id='chat-cancel')
  task.cancel()
  with pytest.raises(asyncio.CancelledError):
    await task
  await asyncio.sleep(0)
  assert task not in chat_turn_tasks._live_turn_tasks
  assert 'chat turn failed' not in caplog.text


def test_scheduling_failure_closes_the_coroutine_and_propagates():
  """Outside a running loop create_task raises; the turn must not leak."""
  ran = []
  async def turn():
    ran.append(True)
  coro = turn()
  with pytest.raises(RuntimeError):
    chat_turn_tasks.spawn_chat_turn(coro, chat_id='chat-unscheduled')
  assert coro.cr_frame is None  # closed, so no "never awaited" warning
  assert ran == [] and not chat_turn_tasks._live_turn_tasks


def test_every_production_run_chat_admission_uses_retained_owner():
  """The HTTP send, programmatic start, and queued continuation share one owner."""
  import ast
  from pathlib import Path
  root = Path(__file__).parents[1] / 'app'
  owners = {
    ('chat_start.py', 'start_programmatic_chat_turn'),
    ('chat.py', '_schedule_continuation'),
    ('routes/chats_stream.py', '_send_message_locked'),
  }
  # Every run_chat( call in the app sits in exactly one of these functions.
  callers = set()
  for source in root.rglob('*.py'):
    tree = ast.parse(source.read_text())
    for function in ast.walk(tree):
      if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == 'run_chat'
        for node in ast.walk(function)
      ):
        callers.add((source.relative_to(root).as_posix(), function.name))
  assert callers == owners
  for path, function in owners:
    tree = ast.parse((root / path).read_text())
    body = next(node for node in ast.walk(tree)
      if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == function)
    calls = [node for node in ast.walk(body) if isinstance(node, ast.Call)]
    assert sum(isinstance(node.func, ast.Name) and node.func.id == 'run_chat'
      for node in calls) == 1, (path, function)
    assert sum(isinstance(node.func, ast.Name) and node.func.id == 'spawn_chat_turn'
      for node in calls) == 1, (path, function)
    assert not any(isinstance(node.func, ast.Attribute) and node.func.attr == 'create_task'
      for node in calls), (path, function)
