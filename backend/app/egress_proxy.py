"""The download exit of shared projects' rooms: public HTTPS only, logged.

An agent room (``scripts/mobius_fence.py``) connects only to its doors. A
shared project's agents install packages, and its builds fetch what they
need, through one more door: this proxy. It accepts ``CONNECT host:443``
and nothing else, connects only to public addresses (``net_utils
.address_refusal``, the policy of every other fetch made for someone else),
so this machine, its private network and cloud metadata stay out of reach,
and plain HTTP is refused so nothing is fetched unencrypted on a room's
behalf. One line per decision goes to ``<data>/logs/room-downloads.log``.

It runs as a process of its own, bound to an unused loopback port that it
reports on its first output line, and stops when the server that started it
does. ``address()`` starts it on first use.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import logging.handlers
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

from app.net_utils import address_refusal

log = logging.getLogger("mobius.room_downloads")

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
MAX_HEAD_BYTES = 16 * 1024
HEAD_TIMEOUT_S = 10
CONNECT_TIMEOUT_S = 10
IDLE_TIMEOUT_S = 300
MAX_CONNECTIONS = 64
START_TIMEOUT_S = 10
_PARENT_CHECK_S = 2


class ExitUnavailable(RuntimeError):
  """The proxy could not start; the message is safe to show."""


def parse_connect_target(request_line: str) -> tuple[str, int] | None:
  parts = request_line.split()
  if len(parts) != 3 or parts[0].upper() != "CONNECT":
    return None
  host, sep, port = parts[1].rpartition(":")
  if not sep or not port.isdigit() or not host or host.startswith("["):
    return None
  return host, int(port)


async def _reply(writer: asyncio.StreamWriter, status: str, reason: str) -> None:
  body = reason.encode() + b"\n"
  writer.write(
    f"HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
    "Connection: close\r\n\r\n".encode() + body
  )
  try:
    await writer.drain()
  finally:
    writer.close()


class _Tunnel:
  """When either direction of one tunnel last moved bytes. A download is
  quiet one way for as long as it lasts (the client sent its request), so
  only a tunnel quiet both ways for ``IDLE_TIMEOUT_S`` is idle."""

  def __init__(self) -> None:
    self.moved_at = asyncio.get_running_loop().time()

  def idle_for(self) -> float:
    return asyncio.get_running_loop().time() - self.moved_at


async def _pipe(
  reader: asyncio.StreamReader, writer: asyncio.StreamWriter, tunnel: _Tunnel,
) -> None:
  try:
    while (wait := IDLE_TIMEOUT_S - tunnel.idle_for()) > 0:
      try:
        chunk = await asyncio.wait_for(reader.read(65536), wait)
      except asyncio.TimeoutError:
        continue  # the loop ends unless the other direction moved meanwhile
      if not chunk:
        break
      tunnel.moved_at = asyncio.get_running_loop().time()
      writer.write(chunk)
      await writer.drain()
  except ConnectionError:
    pass
  finally:
    writer.close()


async def public_addresses(host: str) -> tuple[list[str], str | None]:
  """The host's addresses, or none (with the reason) when any of them is not
  public: a name that also points inside must not reach in on a retry."""
  infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
  addresses = []
  for *_rest, sockaddr in infos:
    refusal = address_refusal(ipaddress.ip_address(sockaddr[0]))
    if refusal is not None:
      return [], refusal
    addresses.append(sockaddr[0])
  return addresses, None


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
  try:
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S)
  except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
    writer.close()
    return
  request_line = head.split(b"\r\n", 1)[0].decode("latin-1")
  target = parse_connect_target(request_line)
  if target is None or target[1] != 443:
    log.info("refused %s", request_line[:120])
    await _reply(writer, "403 Forbidden", "Downloads: only HTTPS (CONNECT to port 443) is allowed.")
    return
  host = target[0]
  try:
    addresses, refusal = await public_addresses(host)
  except OSError:
    addresses, refusal = [], "it did not resolve"
  if not addresses:
    log.info("refused %s: %s", host, refusal or "no address")
    await _reply(writer, "502 Bad Gateway", f"Downloads: {host} has no public address.")
    return
  try:
    up_reader, up_writer = await asyncio.wait_for(
      asyncio.open_connection(addresses[0], 443), CONNECT_TIMEOUT_S,
    )
  except (OSError, asyncio.TimeoutError):
    log.info("unreachable %s", host)
    await _reply(writer, "502 Bad Gateway", f"Downloads: {host} is unreachable.")
    return
  log.info("allowed %s (%s)", host, addresses[0])
  writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
  await writer.drain()
  tunnel = _Tunnel()
  await asyncio.gather(_pipe(reader, up_writer, tunnel), _pipe(up_reader, writer, tunnel))


async def serve(parent: int) -> None:
  slots = asyncio.Semaphore(MAX_CONNECTIONS)

  async def limited(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    async with slots:
      await handle(reader, writer)

  server = await asyncio.start_server(limited, "127.0.0.1", 0, limit=MAX_HEAD_BYTES)
  print(server.sockets[0].getsockname()[1], flush=True)
  async with server:
    # Its server is gone when it has been re-parented.
    while os.getppid() == parent:
      await asyncio.sleep(_PARENT_CHECK_S)


def main() -> int:
  log_file = Path(os.environ.get("DATA_DIR", "/data")) / "logs" / "room-downloads.log"
  log_file.parent.mkdir(parents=True, exist_ok=True)
  handler = logging.handlers.RotatingFileHandler(
    log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
  )
  logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[handler])
  asyncio.run(serve(int(sys.argv[1])))
  return 0


# --- in the server ---------------------------------------------------------------

_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_port: int | None = None


def address() -> tuple[str, int]:
  """The proxy's address, started if it is not running. Blocks for up to
  ``START_TIMEOUT_S``, so call it off the event loop."""
  global _proc, _port
  from app.config import get_settings
  with _lock:
    if _proc is not None and _proc.poll() is None and _port is not None:
      return "127.0.0.1", _port
    _proc = subprocess.Popen(
      [sys.executable, "-m", "app.egress_proxy", str(os.getpid())],
      cwd=str(Path(__file__).resolve().parents[1]),
      env={**os.environ, "DATA_DIR": str(get_settings().data_dir)},
      stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    timer = threading.Timer(START_TIMEOUT_S, _proc.kill)
    timer.start()
    try:
      line = _proc.stdout.readline()
    finally:
      timer.cancel()
    if not line.strip().isdigit():
      _proc.kill()
      raise ExitUnavailable("The download exit could not start.")
    _port = int(line)
    return "127.0.0.1", _port


if __name__ == "__main__":
  sys.exit(main())
