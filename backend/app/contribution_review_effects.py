"""Typed result of one public GitHub effect, separate from its durable claim.

Only a refusal known to precede remote dispatch may release an exact claim.
Transport failures after dispatch remain unknown and must be observed, not retried.
"""
from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import re
import threading
from typing import Generic, Literal, TypeVar

from app.contribution_errors import ContributionSubmitError

_log = logging.getLogger(__name__)

T = TypeVar("T")


class NotDispatched(Exception):
  """A proved refusal, including a provider response certifying no effect."""


@dataclass(frozen=True)
class DispatchResult(Generic[T]):
  state: Literal["not_dispatched", "unknown", "confirmed"]
  receipt: T | None = None
  reason: str = ""

  @classmethod
  def not_dispatched(cls, reason: str) -> "DispatchResult[T]":
    return cls("not_dispatched", reason=reason)

  @classmethod
  def unknown(cls, reason: str) -> "DispatchResult[T]":
    return cls("unknown", reason=reason)

  @classmethod
  def confirmed(cls, receipt: T) -> "DispatchResult[T]":
    return cls("confirmed", receipt=receipt)


_GH_HTTP_STATUS = re.compile(
  r"(?im)^(?:gh:\s*)?HTTP\s+([1-5][0-9]{2})(?=\s*:)"
  r"|^gh:[^\n]{0,240}\(HTTP\s+([1-5][0-9]{2})\)\s*$"
)
_GRAPHQL_REFUSAL_TYPES = {"FORBIDDEN", "NOT_FOUND", "UNPROCESSABLE"}


def _gh_http_status(detail: str) -> int | None:
  match = _GH_HTTP_STATUS.search(detail)
  return int(next(group for group in match.groups() if group)) if match else None


# gh prints GitHub's own sentence, then the status: "gh: Pull Request is not mergeable (HTTP 405)".
_GH_SENTENCE = re.compile(r"(?im)^gh:\s*(.+?)\s*\(HTTP\s+4[0-9]{2}\)\s*$")
# Words that only name the status again: the owner learns nothing from them.
_SAYS_NOTHING = {"validation failed", "forbidden", "not found", "bad request", "unprocessable entity"}
_REASON_CHARS = 300


def _refused_because(sentence: str) -> str | None:
  """GitHub's sentence in the words the owner reads, on one bounded line, or None when it explains nothing.

  Only for a refusal already proved: the words never decide whether something was sent."""
  reason = " ".join("".join(char if char.isprintable() else " " for char in sentence).split())
  if not reason or reason.lower().rstrip(".") in _SAYS_NOTHING:
    return None
  return "GitHub refused: " + (reason if len(reason) <= _REASON_CHARS else reason[:_REASON_CHARS - 1].rstrip() + "…")


def _proved_graphql_refusal(errors: list[dict], data, status: int | None) -> bool:
  """Require typed refusal and no successful mutation field before releasing."""
  safe_status = status is None or 200 <= status < 300 or (400 <= status < 500 and status not in (408, 429))
  if not safe_status:
    return False
  types = [item.get("type") or (item.get("extensions") or {}).get("type")
           or (item.get("extensions") or {}).get("code") for item in errors]
  if not all(isinstance(kind, str) and kind.upper() in _GRAPHQL_REFUSAL_TYPES for kind in types):
    return False
  if data is None:
    return True
  if not isinstance(data, dict) or not data or not all(value is None for value in data.values()):
    return False
  # A nullable mutation resolver can fail as {data:{field:null}, errors:[...]}
  # rather than data:null. Every error must identify a failed root field.
  return all(isinstance(item.get("path"), list) and item["path"]
             and isinstance(item["path"][0], str) and item["path"][0] in data
             for item in errors)


_FIELD_FLAGS = ("-f", "-F", "--field", "--raw-field")


def _is_github_read(args: tuple[str, ...]) -> bool:
  """Whether a `gh` command can only read. Anything not recognised counts as a write.

  Only the shapes the actions send are reads: `api <endpoint>`, a GET with
  fields, and a GraphQL query without a mutation. Any other flag, including a
  field or method attached to its flag or combined with another (-fquery=…,
  -iXPOST), or a body (--input), makes it a write.
  """
  if args[:1] != ("api",):
    return False
  method, fields, positional, rest = None, [], [], iter(args[1:])
  for arg in rest:
    if arg in _FIELD_FLAGS or arg in ("--method", "-X"):
      value = next(rest, None)
      if value is None:
        return False
      if arg in _FIELD_FLAGS:
        fields.append(value)
      else:
        method = value.upper()  # like gh, the last one wins
    elif arg.startswith("-"):
      return False
    else:
      positional.append(arg)
  if len(positional) != 1:
    return False
  if positional == ["graphql"]:
    queries = [field for field in fields if field.startswith("query=")]
    return method is None and bool(queries) and not any(
      "mutation" in query or query.startswith("query=@") for query in queries)
  # gh sends POST by default as soon as a field is given.
  return method == "GET" or (method is None and not fields)


class WriteWatch:
  """A `gh` runner that knows whether one action has started a write.

  An owner's one-use approval may be handed back only when nothing was sent.
  ``close_unsent`` answers that and, in the same step, refuses every later
  write through this runner, so work left running after a failure can never
  send something on an approval that is usable again.
  """

  def __init__(self, gh: Callable):
    self._gh, self._lock, self._sent, self._closed = gh, threading.Lock(), False, False

  def __call__(self, cwd, *args, **kwargs):
    if not _is_github_read(args):
      with self._lock:
        if self._closed:
          raise NotDispatched("The action had already ended, so nothing was sent.")
        self._sent = True
    return self._gh(cwd, *args, **kwargs)

  def close_unsent(self) -> bool:
    with self._lock:
      self._closed = not self._sent
      return self._closed


def classify_dispatch_error(exc: Exception) -> DispatchResult:
  """Classify only a *proved* provider refusal as non-effect.

  A gh transport failure, timeout, 408/429 or 5xx can have reached GitHub.
  Internal response-shape errors also cannot prove that no effect occurred.
  """
  if isinstance(exc, NotDispatched):
    return DispatchResult.not_dispatched(str(exc))
  detail = str(exc)
  if isinstance(exc, ContributionSubmitError) and not (exc.code or "").startswith("merge_response_"):
    status = _gh_http_status(detail)
    if status is None and exc.status_code != 409:
      status = exc.status_code
    if status is not None and 400 <= status < 500 and status not in (408, 429):
      sentence = _GH_SENTENCE.search(detail)
      return DispatchResult.not_dispatched(
        (sentence and _refused_because(sentence.group(1)))
        or f"GitHub refused the request (HTTP {status}); no effect was applied.")
  return DispatchResult.unknown("GitHub did not confirm the request. Reconcile without retry.")


def graphql_mutation_result(response) -> dict:
  """Inspect a `gh api graphql` result obtained with `check=False`.

  gh exits nonzero for GraphQL errors, so its structured stdout must be read
  before a generic transport error can discard a proved no-data rejection.
  """
  try:
    result = json.loads(response.stdout)
  except json.JSONDecodeError:
    if getattr(response, "returncode", 0):
      raise ContributionSubmitError((getattr(response, "stderr", "") or "GitHub GraphQL request failed.")[:600])
    raise
  if not isinstance(result, dict):
    raise ContributionSubmitError("GitHub returned an unexpected GraphQL response.", code="merge_response_invalid_shape")
  if "data" in result and result["data"] is not None and not isinstance(result["data"], dict):
    raise ContributionSubmitError("GitHub returned malformed GraphQL data.", code="graphql_response_invalid_shape")
  if "errors" in result:
    errors = result["errors"]
    if (not isinstance(errors, list) or not errors
        or not all(isinstance(item, dict) and isinstance(item.get("message"), str)
                   and item["message"].strip() and
                   (item.get("extensions") is None or isinstance(item["extensions"], dict))
                   for item in errors)):
      raise ContributionSubmitError("GitHub returned malformed GraphQL errors.", code="graphql_response_invalid_shape")
    _log.warning("GitHub answered a GraphQL mutation with errors: %.2000s", json.dumps(errors))
    status = _gh_http_status(getattr(response, "stderr", "") or "")
    if _proved_graphql_refusal(errors, result.get("data"), status):
      raise NotDispatched(_refused_because(errors[0]["message"])
                          or "GitHub rejected the GraphQL mutation without applying it.")
    # Its words stay in the log: this error's text is read again to classify it, and provider words must not.
    raise ContributionSubmitError("GitHub did not establish whether the GraphQL mutation applied.",
                                  code="graphql_response_uncertain")
  if getattr(response, "returncode", 0):
    raise ContributionSubmitError((getattr(response, "stderr", "") or "GitHub GraphQL request failed.")[:600])
  return result
