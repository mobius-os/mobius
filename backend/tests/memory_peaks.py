"""Measure one operation's peak memory without the test process's own bookkeeping.

tracemalloc traces the whole process, and a coverage tracer records each newly
started code object in a dict that, once it holds tens of thousands, grows by
over a megabyte at a time. Untraced runs start the operation's code first, so
the peak is its own. It takes two: the first creates what the operation keeps
(such as a folder), the second finds it there.
"""

import asyncio
import gc
import tracemalloc

WARMUP_RUNS = 2


def settled_traced_peak(run):
  """Run `run` after its warm-ups; return its result and traced peak in bytes."""
  for _ in range(WARMUP_RUNS):
    run()
  gc.collect()
  tracemalloc.start()
  try:
    result = run()
    return result, tracemalloc.get_traced_memory()[1]
  finally:
    tracemalloc.stop()


async def async_settled_traced_peak(run):
  """The same for a coroutine function."""
  for _ in range(WARMUP_RUNS):
    await run()
  # Let the last warm-up's transports close before collecting them.
  await asyncio.sleep(0)
  gc.collect()
  tracemalloc.start()
  try:
    result = await run()
    return result, tracemalloc.get_traced_memory()[1]
  finally:
    tracemalloc.stop()
