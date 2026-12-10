"""The download exit of shared projects' rooms (``egress_proxy``): HTTPS
CONNECT to public addresses only, every decision logged."""

import asyncio
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from app import egress_proxy


class _Writer:
  def __init__(self):
    self.data = bytearray()

  def write(self, data):
    self.data.extend(data)

  async def drain(self):
    pass

  def close(self):
    pass


def _send(monkeypatch, request: str, resolved: str = "93.184.215.14"):
  """One request to the proxy with every name resolving to ``resolved``;
  returns its reply and the addresses it dialled."""
  family = socket.AF_INET6 if ":" in resolved else socket.AF_INET
  monkeypatch.setattr(
    socket, "getaddrinfo",
    lambda *_a, **_k: [(family, socket.SOCK_STREAM, 6, "", (resolved, 443))],
  )
  dialled = []

  async def open_upstream(address, port):
    dialled.append((address, port))
    upstream = asyncio.StreamReader()
    upstream.feed_eof()
    return upstream, _Writer()

  monkeypatch.setattr(egress_proxy.asyncio, "open_connection", open_upstream)

  async def run():
    reader = asyncio.StreamReader()
    reader.feed_data(request.encode())
    reader.feed_eof()
    writer = _Writer()
    await egress_proxy.handle(reader, writer)
    return writer.data.decode()

  return asyncio.run(run()), dialled


@pytest.mark.parametrize("resolved", [
  "64:ff9b::a9fe:a9fe",  # NAT64 for 169.254.169.254 (is_global says True)
  "::ffff:127.0.0.1", "::127.0.0.1", "127.0.0.1", "10.0.0.1", "172.16.5.4",
  "192.168.1.1", "100.64.0.1", "169.254.169.254", "fd00::1", "fe80::1", "224.0.0.1",
])
def test_it_never_tunnels_to_a_private_loopback_or_nat64_address(monkeypatch, caplog, resolved):
  caplog.set_level("INFO", logger="mobius.room_downloads")
  reply, dialled = _send(monkeypatch, "CONNECT inside.example:443 HTTP/1.1\r\n\r\n", resolved)
  assert reply.startswith("HTTP/1.1 502") and dialled == []
  assert "refused inside.example" in caplog.text


def test_it_tunnels_https_to_a_public_host_and_logs_it(monkeypatch, caplog):
  caplog.set_level("INFO", logger="mobius.room_downloads")
  reply, dialled = _send(monkeypatch, "CONNECT example.com:443 HTTP/1.1\r\n\r\n")
  assert reply.startswith("HTTP/1.1 200 Connection Established")
  assert dialled == [("93.184.215.14", 443)]
  assert "allowed example.com (93.184.215.14)" in caplog.text


@pytest.mark.parametrize("request_line", [
  "GET http://example.com/ HTTP/1.1",
  "CONNECT example.com:80 HTTP/1.1",
  "CONNECT example.com HTTP/1.1",
  "CONNECT [::1]:443 HTTP/1.1",
])
def test_it_refuses_anything_but_https_connect(monkeypatch, request_line):
  reply, dialled = _send(monkeypatch, request_line + "\r\n\r\n")
  assert reply.startswith("HTTP/1.1 403") and dialled == []


def test_the_process_reports_its_port_and_logs_to_the_data_folder(tmp_path):
  backend = Path(egress_proxy.__file__).resolve().parents[1]
  proc = subprocess.Popen(
    [sys.executable, "-m", "app.egress_proxy", str(os.getpid())],
    cwd=backend, env={**os.environ, "DATA_DIR": str(tmp_path)},
    stdout=subprocess.PIPE, stdin=subprocess.DEVNULL,
  )
  try:
    port = int(proc.stdout.readline())
    with socket.create_connection(("127.0.0.1", port), 5) as conn:
      conn.sendall(b"GET http://example.com/ HTTP/1.1\r\n\r\n")
      assert conn.recv(100).startswith(b"HTTP/1.1 403")
  finally:
    proc.kill()
    proc.wait()
  assert "refused GET http://example.com/" in (tmp_path / "logs" / "room-downloads.log").read_text()


def _tunnel_to(monkeypatch, upstream_handler):
  """Runs one CONNECT through ``handle`` to a real loopback server driven by
  ``upstream_handler``, while the client sends nothing after its request and
  never closes. Returns what the client received after the 200."""
  monkeypatch.setattr(
    socket, "getaddrinfo",
    lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 443))],
  )
  real_open_connection = asyncio.open_connection

  async def run():
    server = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(
      egress_proxy.asyncio, "open_connection",
      lambda _address, _port: real_open_connection("127.0.0.1", port),
    )
    reader = asyncio.StreamReader()
    reader.feed_data(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
    writer = _Writer()
    try:
      await asyncio.wait_for(egress_proxy.handle(reader, writer), 10)
    finally:
      server.close()
    return bytes(writer.data).split(b"\r\n\r\n", 1)[1]

  return asyncio.run(run())


def test_a_long_download_is_not_cut_while_only_the_server_streams(monkeypatch):
  # The client sent its request and now only reads, for several idle
  # timeouts: the quiet direction must not end a tunnel that is moving.
  monkeypatch.setattr(egress_proxy, "IDLE_TIMEOUT_S", 0.3)
  chunks = [b"%04d" % i for i in range(30)]

  async def stream(_reader, writer):
    try:
      for chunk in chunks:  # 30 x 0.05 s = five idle timeouts, never pausing 0.3 s
        writer.write(chunk)
        await writer.drain()
        await asyncio.sleep(0.05)
    finally:
      writer.close()

  assert _tunnel_to(monkeypatch, stream) == b"".join(chunks)


def test_a_tunnel_quiet_both_ways_still_closes(monkeypatch):
  monkeypatch.setattr(egress_proxy, "IDLE_TIMEOUT_S", 0.3)
  upstream_closed = []

  async def silent(reader, writer):
    upstream_closed.append(await reader.read() == b"")
    writer.close()

  assert _tunnel_to(monkeypatch, silent) == b""
  assert upstream_closed == [True]
