"""Shared streaming response helpers."""

import os

import anyio
from fastapi.responses import FileResponse, StreamingResponse


class ClosingStreamingResponse(StreamingResponse):
  """Close the event iterator when ASGI abandons an in-flight body send."""

  async def __call__(self, scope, receive, send):
    try:
      await super().__call__(scope, receive, send)
    finally:
      close = getattr(self.body_iterator, "aclose", None)
      if close is not None:
        # A server can cancel the outer ASGI task as well as Starlette's body
        # task. Re-enter the suspended async generator even in that state.
        with anyio.CancelScope(shield=True):
          await close()


class AnchoredFileResponse(FileResponse):
  """Serve an already-open inode without letting ASGI reopen a mutable path."""

  def __init__(self, file_fd: int, **kwargs):
    self._file_fd = file_fd
    super().__init__(f"/proc/self/fd/{file_fd}", **kwargs)

  async def __call__(self, scope, receive, send):
    # A pathsend-capable server may resolve the path after this app coroutine
    # returns. Force FileResponse's ordinary range-aware read while our held
    # descriptor is still alive.
    extensions = scope.get("extensions") or {}
    if "http.response.pathsend" in extensions:
      scope = {**scope, "extensions": {
        key: value for key, value in extensions.items()
        if key != "http.response.pathsend"
      }}
    try:
      await super().__call__(scope, receive, send)
    finally:
      os.close(self._file_fd)
