"""No async function waits for a slow command on the event loop.

Every request and stream shares one event loop. A ``gh`` or Git command, a
startup check or a project copy that an ``async def`` calls directly stalls
the whole server until it ends: one ``gh`` call may take
``SUBMIT_TIMEOUT_SECONDS``. Await it through ``settled.run_settled``, or
``asyncio.to_thread`` outside a lock.

The lint follows direct calls between the app's module-level functions. It
does not see methods, callbacks, or a call through a local function.
"""
import ast
from pathlib import Path

from app.github_contribution_contract import SUBMIT_TIMEOUT_SECONDS

_APP = Path(__file__).resolve().parents[1] / "app"

_SLOW = {
  ("github_contribution_git", "_run_cmd"),  # every gh and contribution Git command
  ("platform_update", "_git"),
  ("app_git", "_spooled_git_tree"),  # reads a whole source tree
  ("project_builders", "_copy_project_sources"),
  ("restart_util", "run_candidate_startup_check"),
}


def _frame_calls(function):
  """Calls the function makes itself, not those of a nested function."""
  pending = list(function.body)
  while pending:
    node = pending.pop()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
      continue
    if isinstance(node, ast.Call):
      yield node
    pending.extend(ast.iter_child_nodes(node))


def _names(tree, modules) -> dict:
  """What each imported name is: a module of the app, or a function in one."""
  names = {}
  for node in ast.walk(tree):
    if not isinstance(node, ast.ImportFrom) or node.module is None:
      continue
    if node.module != "app" and not node.module.startswith("app."):
      continue
    package = node.module.removeprefix("app").removeprefix(".")
    for alias in node.names:
      dotted = f"{package}.{alias.name}".removeprefix(".")
      names[alias.asname or alias.name] = (
        (dotted, None) if dotted in modules else (package, alias.name)
      )
  return names


def _loop_waits(sources: dict[str, str], slow=frozenset(_SLOW)) -> set[str]:
  trees = {module: ast.parse(source) for module, source in sources.items()}
  names = {module: _names(tree, trees) for module, tree in trees.items()}
  functions = {
    (module, node.name): node
    for module, tree in trees.items() for node in tree.body
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
  }

  def target(module, call):
    function = call.func
    if isinstance(function, ast.Name):
      found = (module, function.id)
    elif isinstance(function, ast.Attribute) and isinstance(function.value, ast.Name):
      owner, member = names[module].get(function.value.id, (None, None))
      found = (owner, function.attr) if member is None else (None, None)
    else:
      return None
    # Follow a name re-exported by another module to where it is defined.
    while found not in functions and found[0] in names:
      following = names[found[0]].get(found[1])
      if following is None or following[1] is None or following == found:
        return None
      found = following
    return found

  calls = {
    key: [(call.lineno, target(key[0], call)) for call in _frame_calls(node)]
    for key, node in functions.items()
  }
  waits = set(slow)
  while True:
    reached = {
      key for key, node in functions.items()
      if key not in waits and isinstance(node, ast.FunctionDef)
      and any(callee in waits for _line, callee in calls[key])
    }
    if not reached:
      break
    waits |= reached
  return {
    f"{module}.{name}:{line} calls {callee[1]}"
    for (module, name), node in functions.items()
    if isinstance(node, ast.AsyncFunctionDef)
    for line, callee in calls[module, name] if callee in waits
  }


def test_the_lint_follows_a_slow_call_but_not_one_handed_to_a_worker():
  sources = {
    "tool": "def run(): pass\ndef look(): return run()\n",
    "facade": "from app.tool import look\n",
    "routes.page": (
      "from app import tool\n"
      "from app.facade import look as see\n"
      "async def direct():\n"
      "  async with lock:\n"
      "    tool.look()\n"
      "async def renamed():\n"
      "  return see()\n"
      "async def in_worker():\n"
      "  await run_settled(tool.look)\n"
      "  await to_thread(lambda: see())\n"
      "def threaded():\n"
      "  return see()\n"
    ),
  }
  assert _loop_waits(sources, slow={("tool", "run")}) == {
    "routes.page.direct:5 calls look", "routes.page.renamed:7 calls look",
  }


def test_no_async_function_waits_for_a_slow_command_on_the_event_loop():
  sources = {
    ".".join(path.relative_to(_APP).with_suffix("").parts): path.read_text(encoding="utf-8")
    for path in sorted(_APP.rglob("*.py"))
  }
  for module, name in _SLOW:
    assert f"def {name}(" in sources[module], f"{module}.{name} moved; update _SLOW"

  found = _loop_waits(sources)

  assert not found, (
    "These async functions wait for a slow command on the event loop, where "
    f"it stalls every request for up to {SUBMIT_TIMEOUT_SECONDS} seconds. "
    f"Await it through settled.run_settled: {sorted(found)}"
  )
