"""Fast checks of a file by its type.

After two people's changes are combined automatically, the combination is
checked: a JSON, TOML or YAML file still reads; Python, JavaScript or
TypeScript (JSX too) still parses; a Markdown file's links to its own
headings and to the project's files still lead somewhere; and no text keeps
conflict markers. ``breaks`` blames the combination only when both versions
it combined pass the same check and the combination does not: a file that
was already broken on one side is never a clash of the combination's
making.

Checks are cheap and bounded: files over ``MAX_CHECK_BYTES`` are not
checked, and a check that cannot run (no Node, a timeout) counts as passed,
never as a failure. Nothing here runs on an ordinary save, only when a
combination is made.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_CHECK_BYTES = 1024 * 1024
NODE_TIMEOUT_S = 8
JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx"})
MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})


@dataclass(frozen=True)
class Result:
  ok: bool
  error: str | None = None


PASSED = Result(True)


def kind_of(path: str) -> str | None:
  suffix = PurePosixPath(path).suffix.lower()
  if suffix == ".json":
    return "json"
  if suffix == ".toml":
    return "toml"
  if suffix in (".yaml", ".yml"):
    return "yaml"
  if suffix == ".py":
    return "python"
  if suffix in JS_SUFFIXES:
    return "javascript"
  if suffix in MARKDOWN_SUFFIXES:
    return "markdown"
  return None


def _conflict_markers(text: str) -> bool:
  return any(line.startswith(("<<<<<<< ", ">>>>>>> ")) or line == "=======" for line in text.splitlines())


def check_many(path: str, contents: list[bytes], *, project_files: set[str] | None = None) -> list[Result]:
  """The check of ``path``'s kind for each of several versions of it (the
  JavaScript ones in one Node run)."""
  results: list[Result | None] = []
  scripts: list[tuple[int, str]] = []
  kind = kind_of(path)
  for index, content in enumerate(contents):
    if len(content) > MAX_CHECK_BYTES:
      results.append(PASSED)
      continue
    try:
      text = content.decode("utf-8")
    except UnicodeDecodeError:
      results.append(PASSED)  # not text: never combined (line_merge.merge_lines)
      continue
    if _conflict_markers(text):
      results.append(Result(False, "conflict markers are left in the text"))
      continue
    if kind == "javascript":
      results.append(None)
      scripts.append((index, text))
      continue
    results.append(_check_text(kind, path, text, project_files))
  if scripts:
    answers = _node_check(PurePosixPath(path).suffix.lower(), [text for _index, text in scripts])
    for (index, _text), answer in zip(scripts, answers):
      results[index] = answer
  return [result or PASSED for result in results]


def check(path: str, content: bytes, *, project_files: set[str] | None = None) -> Result:
  return check_many(path, [content], project_files=project_files)[0]


def breaks(path: str, ours: bytes, theirs: bytes, combined: bytes, *,
           project_files: set[str] | None = None) -> str | None:
  """Why the combination of ``ours`` and ``theirs`` is broken when both of
  them pass the check of the file's kind; else None."""
  first = check(path, combined, project_files=project_files)
  if first.ok:
    return None
  sides = check_many(path, [ours, theirs], project_files=project_files)
  if all(side.ok for side in sides):
    return first.error or "the combined file does not check"
  return None


# -- by kind ---------------------------------------------------------------------------

def _check_text(kind: str | None, path: str, text: str, project_files: set[str] | None) -> Result:
  try:
    if kind == "json":
      json.loads(text)
    elif kind == "toml":
      tomllib.loads(text)
    elif kind == "yaml":
      import yaml
      for _document in yaml.safe_load_all(text):
        pass
    elif kind == "python":
      compile(text, path, "exec", dont_inherit=True)
    elif kind == "markdown":
      return _markdown_links(path, text, project_files)
  except SyntaxError as exc:
    return Result(False, f"{exc.msg} (line {exc.lineno})")
  except (ValueError, tomllib.TOMLDecodeError) as exc:
    return Result(False, str(exc).splitlines()[0][:200])
  except (RecursionError, MemoryError):
    return PASSED
  except Exception as exc:  # yaml's errors
    if type(exc).__module__.startswith("yaml"):
      mark = getattr(exc, "problem_mark", None)
      where = f" (line {mark.line + 1})" if mark is not None else ""
      return Result(False, f"{getattr(exc, 'problem', None) or str(exc).splitlines()[0]}"[:200] + where)
    raise
  return PASSED


_LINK = re.compile(r"!?\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_FENCE = re.compile(r"^(```|~~~)")


def _slug(heading: str) -> str:
  """A heading's anchor, as GitHub and most renderers make it."""
  text = re.sub(r"[`*_~\[\]()<>]", "", heading.strip().lower())
  text = re.sub(r"[^\w\- ]", "", text)
  return text.replace(" ", "-")


def _markdown_links(path: str, text: str, project_files: set[str] | None) -> Result:
  anchors: set[str] = set()
  links: list[tuple[int, str]] = []
  fenced = False
  for number, line in enumerate(text.splitlines(), 1):
    if _FENCE.match(line.strip()):
      fenced = not fenced
      continue
    if fenced:
      continue
    heading = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
    if heading:
      slug, count = _slug(heading.group(1)), 1
      while slug in anchors:  # repeated headings get -1, -2, ...
        slug = f"{_slug(heading.group(1))}-{count}"
        count += 1
      anchors.add(slug)
    links += [(number, match.group(1)) for match in _LINK.finditer(line)]
  folder = PurePosixPath(path).parent
  for number, target in links:
    if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("//"):
      continue  # a web address or another scheme
    file_part, _, anchor = target.partition("#")
    if not file_part:
      if anchor and anchor.lower() not in anchors:
        return Result(False, f"the link to #{anchor} on line {number} leads to no heading")
      continue
    if project_files is None:
      continue
    resolved = os.path.normpath(str(folder / file_part.split("?", 1)[0])).lstrip("./")
    if resolved.startswith(".."):
      continue
    if resolved not in project_files and not any(name.startswith(resolved.rstrip("/") + "/") for name in project_files):
      return Result(False, f"the link to {file_part} on line {number} leads to no file")
  return PASSED


def _babel_parser() -> Path | None:
  from app.app_compile_contract import runtime_node_path
  candidates = [runtime_node_path(), Path("/app/shell-src/node_modules"),
                Path(__file__).resolve().parents[2] / "frontend" / "node_modules"]
  for folder in candidates:
    found = folder / "@babel" / "parser"
    if (found / "package.json").is_file():
      return found
  return None


def _node_check(suffix: str, texts: list[str]) -> list[Result]:
  parser = _babel_parser()
  if parser is None:
    return [PASSED] * len(texts)  # nothing to check with here
  try:
    result = subprocess.run(
      ["node", str(Path(__file__).with_name("syntax_check.mjs")), str(parser)],
      input=json.dumps({"files": [{"suffix": suffix, "text": text} for text in texts]}).encode(),
      capture_output=True, timeout=NODE_TIMEOUT_S, check=False,
    )
    answers = json.loads(result.stdout or b"null")
  except (OSError, subprocess.TimeoutExpired, ValueError):
    return [PASSED] * len(texts)
  if not isinstance(answers, list) or len(answers) != len(texts):
    return [PASSED] * len(texts)
  return [Result(True) if answer.get("ok") else Result(False, str(answer.get("error") or "")[:300]) for answer in answers]


# -- checked combinations ----------------------------------------------------------------

@dataclass(frozen=True)
class Combined:
  content: bytes | None  # None: no combination (the lines clash, or it breaks the file)
  problem: str | None = None  # why a line-by-line combination was not kept


def project_files_of(root: Path | None) -> set[str] | None:
  if root is None:
    return None
  from app import project_scan
  return set(project_scan.scan(Path(root), project_scan.IgnoreRules(), project_scan.RevisionCache()).files)


def combine(path: str, base: bytes, ours: bytes, theirs: bytes, *, root: Path | None = None) -> Combined:
  """Combine two edits line by line (``line_merge.merge_lines``) and check
  the combination: one that breaks the file where both edits alone did not
  is no combination (``problem`` says why), so it is kept as a clash with
  both versions, never written."""
  from app import line_merge
  merged = line_merge.merge_lines(base, ours, theirs)
  if merged is None or merged in (ours, theirs):
    return Combined(merged)  # nothing of two edits combined: nothing to check
  files = project_files_of(root) if kind_of(path) == "markdown" else None
  problem = breaks(path, ours, theirs, merged, project_files=files)
  return Combined(None, problem) if problem else Combined(merged)
