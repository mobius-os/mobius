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
| `backend/app/platform_tools.py` | Which tools each role is offered (owner, helper, confined app agent), and whether other app tools are reached through `app_tool`. A role that sees a tool in its own shape under the same name (a helper's tasks-only `update_goal`) has it in `tool_contract.ROLE_DEFINITIONS`. |
| `backend/scripts/mobius_control_mcp.py` | How each tool runs. It renders `tools/list` from the contract. |
| `backend/app/tool_contract.json` | Generated snapshot: tools, per-role lists and role views, retired names, digest. |
| `backend/tests/test_tool_contract.py` | Fails on a stale snapshot or an unversioned change. |

Installed apps' tools are declared in each app's manifest and are not part of
this file's revisions; they have their own record (below). Neither are owner
connections' tools (Gmail, Drive and so on): on an engine that cannot defer
tools, their broker lists each one as a one-line summary under its own name
and annotations, plus a read-only `tool_instructions(tools)` that returns full
definitions (`backend/app/connectors.py`, `summarize_tool`).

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
  | `unknown_tool` | No such tool. Nothing ran. A retired name adds `retired`, `replaced_by` and `call` (this very call rewritten for its replacement), and the message gives the new shape. |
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

## One tool, several forms

A merged tool takes exactly one form per call, and its description says which
argument picks each. A call with no form, two forms, or a form with an argument
it does not take is refused as `invalid_args` naming what to pass (`missing`,
or `invalid` entries such as `cancel cannot be combined with delay_secs`), so
an empty `{}` from a weaker model is answered with the forms, never guessed.

| Tool | Forms |
|---|---|
| `list_agents` | none: this chat's helpers; `helper`: one helper's latest result; `peers: true`: other chats' agents and the broadcast scope (was `list_agent_peers`). |
| `update_goal` | coordinator: the plan and outcome fields; helper: its own view, `tasks` alone, for its assigned branch (was `update_goal_tasks`). |
| `declare_wait` | `github_checks`, `command` or `delay_secs`, each with `description`; `decision: {chat_id, question_id}` alone (was `wait_for_decision`); `cancel: <wait_id>` alone (was `cancel_wait`). |
| `read_more` | `cursor`; `message_id` (was `read_agent_message`); `work_key` with `field` and `digest` (was `read_work_claim`). |

A form keeps the authority its old tool had: `peers` and `message_id` need the
peer network (a run offered `send_agent_message`), `work_key` needs work
claims, and a helper's `update_goal` cannot name an outcome or adopt a helper.

## Installed apps' tools

An app's tools are part of its accepted capability contract (`agent.tools`),
which every apply, install and Store update rewrites. They get the same check
as Möbius's own without a new approval step: each time a contract is written
(`app_tool_revisions.py`, a session hook, plus a boot pass for contracts
written outside the ORM), what agents see of the app's tools (agent-facing
name, description, input schema, `always_load`) is compared with the app's last
recorded surface, and a difference becomes the app's next tool revision
(`app_tool_revisions` table): the full surface, what was added, removed,
changed (by field) or reordered, and the app version it came from. Nothing is
refused or held; `apply_app` names the new revision in its warnings, and
`GET /api/apps/{id}/tool-revisions` lists the history. `GET
/api/apps/tool-surface` names the exact set live runs are offered: one digest
over every live app's surface, with each app's tool revision, beside this
contract's revision and digest, which is what a run or training example cites
as its tool set. `routine` is chat display only and is not part of a surface.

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
| 2 | Fewer, final tools, no ability lost: `list_agent_peers` → `list_agents(peers=true)`; `update_goal_tasks` → `update_goal` (a helper's tasks-only view, `ROLE_DEFINITIONS`); `wait_for_decision` → `declare_wait(decision=…)` and `cancel_wait` → `declare_wait(cancel=…)`; `read_agent_message` and `read_work_claim` → `read_more(message_id=…)` and `read_more(work_key=…, field=…, digest=…)`, whose excerpts now name those calls. A retired name's refusal carries its exact replacement call; cursors issued before this revision still read. `request_key`'s definition roughly halves: `inject` lists only its `type`, the shapes live in the secure-input skill, and the control server names any field a type lacks or does not take. Shorter `update_goal` outcome field descriptions; `send_agent_message` and `list_agents` name the peers form. New `app_tool(tool, arguments?)`, offered to owner and helper runs only when the model's engine cannot defer tools behind a tool search (Möbius and app-provided models on the Codex engine): it reads or runs an installed app's tool, and its `tool` enum is filled per run with the live names. Tools an app loads up front (`always_load`) are still offered directly. Installed apps' tools get a recorded revision on every change (above). |
| 3 | `owner_input` takes `links` (label and url, at most four) on questions and approvals, shown beside the request; a pull request named in full in the prompt or the work_key is linked by the platform. |
| 4 | `spawn_agent`'s `provider` has no fixed enum in the contract: the control server lists the run's live providers (`MOBIUS_HELPER_PROVIDERS`, registered and switched on, app-provided ones included) as its enum, as `app_tool` does with live names. Without that setting it has no enum and the platform checks the provider. |
| 5 | `list_apps` takes `official`: the official App Store apps, whether each is installed, and a link to its Store page. |
| 6 | `owner_input` gains kind `edit_mode`: while "Let the agent change Möbius itself" is off, the agent asks with only a one-line `reason`, and the platform writes the card (Turn on / Not now) whose Turn on saves the switch. `update` revises the reason. With the new `owner_message` (an owner-typed message in the acting chat) beside the reason, it is recorded already settled, once per cited message, and allows Möbius changes in that chat only. `open_item`'s settings sections add `customization`. |
| 7 | `claim_agent_work`'s example key names a private review, not a merge: a merge or other pull request status change is claimed by the guarded card that asks the owner for it. |
| 8 | `open_item`'s settings sections add `updates`: Möbius's own updates. |
| 9 | New `remember_for_project(fact)`, offered only to a chat in a project (its own role row, `owner_in_project`) and to a shared project's editing agents: saves one fact for the project's shared memory, which Möbius files into its notes. |
| 10 | `open_item`'s settings sections add `devices` (paired devices and Möbius-to-Möbius access) and `shared-mobius` (people with access to this Möbius and Möbius shared with you). |
| 11 | `owner_input` questions take `for`: in a shared chat, the one person who may answer (`"@handle"` or `"owner"`); left out, anyone may, as before. |
| 12 | `owner_input`'s `resolve` with `source: owner_message` also settles an ordinary approval, by words the owner typed on that card's current wording, with the chosen option's exact label as `answer`. Publishing, a set card, app approvals, restarts and secrets still need the tick. |
