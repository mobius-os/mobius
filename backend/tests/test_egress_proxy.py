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
