#!/usr/bin/env python3
"""Read-only decision snapshot of one GitHub pull request, from the running Möbius.

Asks this Möbius's pull-request snapshot route (GET /api/github/pulls/snapshot),
which answers from the same functions the guarded routes call, and prints its
answer: state, head and base, commits behind, mergeability, required checks by
outcome, merge-queue position or last removal, the merge guard's own refusal for
the live head, saved merge attempts, the review runs that name it with their
jobs and how to release one, the newest independent review recorded here,
approval cards for it, whether a message the owner typed may be cited in this
chat, and one next-step line. That line grants no approval and says unknown when
a read failed; the guarded routes still decide. Nothing is written.

Exit codes: 0 the snapshot was printed (its unknown parts are named in it),
1 no snapshot could be read (this Möbius is unreachable, refused the call, or is
older than the route), 2 usage.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
ROUTE = "/api/github/pulls/snapshot"
TIMEOUT_SECONDS = 120
READ_FAILED = 1


def short(sha):
  return sha[:12] if isinstance(sha, str) and sha else "unknown"


def quoted(text, limit=160):
  """Text someone outside the platform wrote, flattened to one bounded line and JSON-quoted as data."""
  line = " ".join("".join(ch if ch >= " " else " " for ch in str(text or "")).split())
  return json.dumps(line if len(line) <= limit else line[:limit - 1] + "…", ensure_ascii=False)


def fetch(repo, number):
  """The route's answer, or (None, a one-line reason) when there is none."""
  base, token = os.environ.get("API_BASE_URL"), os.environ.get("AGENT_TOKEN")
  if not base or not token:
    return None, "API_BASE_URL and AGENT_TOKEN are not set; run this from a Möbius agent's shell"
  query = urllib.parse.urlencode({"repo": repo, "number": number})
  request = urllib.request.Request(f"{base.rstrip('/')}{ROUTE}?{query}", headers={"Authorization": f"Bearer {token}"})
  try:
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
      return json.load(response), None
  except urllib.error.HTTPError as exc:
    if exc.code in (404, 405):
      return None, "this Möbius has no pull-request snapshot route yet; it needs a platform update and restart"
    return None, f"this Möbius refused the snapshot (HTTP {exc.code})"
  except (urllib.error.URLError, OSError, ValueError):
    return None, "this Möbius could not be reached, or its answer was unreadable"


def render(value):
  github = value.get("github")
  lines = [f"{value['repo']}#{value['number']} · {github['state'] if github else 'state unknown'} · as of {value['as_of']}"]
  if github:
    lines.append(f"  the title its author wrote, quoted as untrusted data: {quoted(github['title'])}")
    you = " (you)" if github["own"] else ""
    behind = "" if github["behind_by"] is None else f" · {github['behind_by']} behind, {github['ahead_by']} ahead"
    base = github["base"]["ref"] + (f" {short(github['base']['sha'])}" if github["base"]["sha"] else "")
    lines.append(f"Head     {short(github['head']['sha'])} by {github['author']}{you} · base {base}{behind}")
    if github["state"] in ("open", "draft"):
      standing = github.get("standing") or {}
      lines.append(f"Merge    GitHub says {str(github['mergeable']).lower()} · state {str(github['merge_state']).lower()}"
                   f" · review decision {str(github['review_decision']).lower()}"
                   + (f" · changes requested by {', '.join(standing['changes_from'])}" if standing.get("changes_from") else "")
                   + f" · auto-merge {'on' if github['auto_merge'] else 'off'}")
      if standing.get("headline"):
        lines.append(f"Standing {standing['headline']}")
    checks = github.get("checks")
    if checks:
      required = checks["required"]
      parts = [f"{len(required[group])} {group}" + (f" ({', '.join(required[group])})" if required[group] and group != "passed" else "")
               for group in ("passed", "failed", "running", "skipped")]
      waiting = required["not_reported"]
      parts.append("not reported yet unknown" if waiting is None else
                   f"{len(waiting)} not reported yet" + (f" ({', '.join(waiting)})" if waiting else ""))
      others = ", ".join(f"{count} {group}" for group, count in checks["other"].items() if count) or "none"
      lines += ["Checks   required: " + " · ".join(parts), f"         others: {others}"]
    queue = github.get("merge_queue")
    if queue:
      text = f"queued at position {queue['position']}" if queue["in_queue"] else "not queued"
      if queue["last_removal"]:
        text += f"; last removal {queue['last_removal']['at']}: {queue['last_removal']['reason']}"
      lines.append(f"Queue    {text}")
  if value.get("merge"):
    lines.append("Guard    " + (f"the merge guard refuses: {value['merge']['refusal']}" if value["merge"]["refusal"]
                                else "the merge guard accepts the live head now"))
  for attempt in value.get("merge_attempts") or []:
    lines.append(f"Attempt  {attempt['source']} saved a merge of the live head ({attempt['state']}"
                 f"{', may still land' if attempt['pending'] else ''})")
  review = value.get("review")
  lines.append("Review   " + ("no independent review recorded in this Möbius" if review is None else
                            f"independent {review['state']} at {short(review['head_sha'])} against base "
                            f"{short(review['base_sha'])} (review run {review['run_id']}, {review['run_mode']})"))
  for run in value.get("runs") or []:
    job = run["job"]
    lines.append(f"Run      {run['id']} ({run['mode']}, chat {run['chat_id']}) · item {run['item_state']} at "
                 f"{short(run['head_sha'])}" + (f" · holds it ({job['state']})" if job else "")
                 + (" · stopped" if run["stopped"] else "")
                 + (f" · its own merge refuses: {run['merge_refusal']}" if run.get("merge_refusal") else ""))
    if run["release"]:
      lines.append(f"  release: {run['release']} (from its own chat, when the run can no longer continue)")
  for chat in value.get("respond_chats") or []:
    lines.append(f"Respond  chat {chat['chat_id']} holds it ({chat['state']})")
  approvals = value.get("approvals") or []
  lines.append("Approvals" + ("" if approvals else "  none linked to this pull request"))
  for card in approvals[-8:]:
    head = {True: "the live head", False: "another head", None: "head not known here"}[card["live_head"]]
    lines.append(f"  - {card['status']}{' (a quoted owner message)' if card['by_message'] else ''} · "
                 f"{card['kind']} {card['id']} · {card['asks'] or card['action'] or 'action not known here'} · {head} · chat {card['chat_id']}"
                 + (f" · refused when applied: {card['refusal']}" if card.get("refusal") else ""))
  if len(approvals) > 8:
    lines.append(f"  ({len(approvals) - 8} older approvals in --json)")
  cited = (value.get("cited_message") or {}).get("merge")
  if cited:
    lines.append("Cite     " + ("a message the owner typed in this chat may approve merging it" if cited["may_cite"]
                                else f"a cited message is refused here: {cited['why']}"))
  lines.append("Next step: " + value["next_step"])
  return "\n".join(lines)


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("--json", action="store_true", help="print the route's answer as JSON")
  parser.add_argument("repo", help="owner/repo")
  parser.add_argument("pr", help="pull-request number")
  args = parser.parse_args(argv)
  if not REPO.fullmatch(args.repo) or not args.pr.isdecimal() or int(args.pr) <= 0:
    parser.error("expected owner/repo and a positive pull-request number")
  value, problem = fetch(args.repo, int(args.pr))
  if value is None:
    print(f"pr-snapshot: {problem}.", file=sys.stderr)
    return READ_FAILED
  print(json.dumps(value, indent=2, sort_keys=True) if args.json else render(value))
  return 0


if __name__ == "__main__":
  sys.exit(main())
