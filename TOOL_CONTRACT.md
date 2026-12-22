# Agent tool contract

Möbius's platform tools (Goals, owner requests, helpers, peers, waits, claims,
workspace and app controls) are one versioned contract. Models learn these
names and shapes, and agents written against older wording keep using them,
so a change is a contract change: cheap to make, but it must be deliberate and
recorded.

## Where it lives

| File | Owns |
|---|---|
| `backend/app/tool_contract.py` | Every platform tool's name and wire definition, retired names (data for rewriting historical calls), revision history. Standard library only. |
| `backend/app/platform_tools.py` | Which tools each role is offered (owner, helper, confined app agent). |
| `backend/scripts/mobius_control_mcp.py` | How each tool runs. It renders `tools/list` from the contract. |
| `backend/app/tool_contract.json` | Generated snapshot: tools, per-role lists, retired names, digest. |
| `backend/tests/test_tool_contract.py` | Fails on a stale snapshot or an unversioned change. |

Installed apps' tools are declared in each app's manifest and are not part of
this file's revisions.

## Results, errors and pages

- A successful call returns the tool's own result (JSON or text).
- A failed call returns `isError: true` with one shape:
  `{"error": {"code": "...", "message": "...", "status": 409, ...facts}}`.
  The `code` is the contract a model acts on, and the `message` may change.
  Shared codes:

  | Code | Meaning |
  |---|---|
  | `invalid_args` | Unknown or missing arguments (`unknown`, `missing`, `expected`, `did_you_mean`), a value of the wrong type or outside its enum (`invalid`), or a value the tool cannot use. Nothing ran. |
  | `not_available_in_role` | The tool exists but this run (helper, owner, app agent) is not offered it. |
  | `unknown_tool` | No such tool, including a retired name. Nothing ran. |
  | `bad_request`, `forbidden`, `not_found`, `conflict`, `gone`, `too_large`, `refused`, `rate_limited`, `upstream_error` | The platform's HTTP refusal, by status, when it gave no typed code. `status` is included. |
  | backend typed codes | e.g. `compile_failed`, `quote_changed`, passed through as-is. |
  | `outcome_unknown` | No readable answer arrived (a timeout, a lost connection, a reply cut short or not decodable); the action may or may not have happened. Check state before retrying, or follow the message's exact-retry guidance. |
  | `stale` | A paged result changed between pages; read it again from the start. |
  | `invalid_cursor` | `read_more` got a cursor no page issued. |
  | `app_tools_unavailable` | The installed-app tool catalogue could not be read. |
  | `failed` | Any other failure. |

- Before a tool runs, its arguments are checked against its published
  schema: names, required arguments, declared types and enum values,
  including inside nested objects and list items. A wrong argument never
  reaches the tool. Types follow JSON Schema, so an integer is judged by
  value: `7.0` is the integer 7 and reaches the tool as 7, while `true` and
  `7.5` are not integers. Null for an optional argument is left to the tool, which
  mostly reads it as absent. Lengths, patterns and numeric ranges are
  checked by the tool or the platform, whose refusal names the exact rule.
- A result too long for one tool result ends with
  `next page: read_more(cursor="...")`. The cursor is the read itself, so
  `read_more` re-reads the source and refuses a page of a changed result
  (`stale`). It only ever reads: a cursor cannot carry a change.

## Changing a tool

1. Edit the definition in `tool_contract.py` (or a role list in `platform_tools.py`).
2. Increment `CONTRACT_REVISION`, then run
   `python3 backend/scripts/render_tool_contract.py` and append the printed
   digest to `REVISION_DIGESTS`.
3. Run `python3 backend/scripts/render_tool_contract.py --write`.
4. When a name is renamed or removed, add it to `RETIRED_TOOLS` with its
   replacement.
5. Add a changelog line below.

## Changelog

| Revision | Change |
|---|---|
| 1 | Initial contract: definitions moved out of the control server; uniform error results with stable codes and a schema check (names, presence, types, enum values) before every call; `read_more(cursor)` replaces the `offset`/`version` paging arguments of `update_goal`, `read_goal`, `read_work_claim` and `read_agent_message`, offered to owner and helper runs. Retired names recorded: `request_question`, `request_approval`, `request_restart`, `request_secret` (→ `owner_input`), `checkpoint_chat` (→ chat-note block). |
| 2 | `owner_input` takes `links` (label and url, at most four) on questions and approvals, shown beside the request; a pull request named in full in the prompt or the work_key is linked by the platform. |
