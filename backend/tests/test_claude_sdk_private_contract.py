from types import SimpleNamespace

from app.claude_sdk_contract import transport_process_pid


def test_transport_process_pid_owns_the_private_child_chain():
  client = SimpleNamespace(
    _transport=SimpleNamespace(_process=SimpleNamespace(pid=42)),
  )
  assert transport_process_pid(client) == 42
  assert transport_process_pid(SimpleNamespace()) is None
  assert transport_process_pid(SimpleNamespace(
    _transport=SimpleNamespace(_process=SimpleNamespace(pid=1)),
  )) is None


def test_client_is_idle_needs_a_live_cli_a_live_reader_and_nothing_unread():
  from app.claude_sdk_contract import client_is_idle

  def client(*, returncode=None, closed=False, read_done=False, unread=0):
    stats = SimpleNamespace(current_buffer_used=unread)
    return SimpleNamespace(
      _transport=SimpleNamespace(_process=SimpleNamespace(returncode=returncode)),
      _query=SimpleNamespace(
        _closed=closed,
        _read_task=SimpleNamespace(done=lambda: read_done),
        _message_receive=SimpleNamespace(statistics=lambda: stats),
      ),
    )

  assert client_is_idle(client())
  assert not client_is_idle(client(returncode=1))
  assert not client_is_idle(client(closed=True))
  assert not client_is_idle(client(read_done=True))
  assert not client_is_idle(client(unread=1))
  assert not client_is_idle(SimpleNamespace())
