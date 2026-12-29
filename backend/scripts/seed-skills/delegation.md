---
name: delegation
description: Read before delegating bounded work with Möbius's built-in helper tools. No app is required; helpers inherit the calling turn's settings unless explicit preferences override them.
---

# Delegating bounded work

Use `spawn_agent`, `message_agent`, `stop_agent`, and `list_agents`. These are
platform capabilities; no app is needed. Do not launch a
provider CLI or use a provider's native helper tools as a substitute.

Delegate work that benefits from independent review, parallelism, or isolation.
Keep small sequential work local. Before starting, say which provider/model
will do what. Avoid paid test calls unless the owner approved them.

## Start a helper

- Give `name` a stable task key. Reusing it within the same logical parent run
  attaches to the existing task rather than duplicating work. Attachment must
  retain its original prompt and policy. If defaults changed, inspect the
  existing helper and pass its original settings explicitly; do not invent a
  new task key merely to bypass a conflict.
- Give each helper a short `title`: the name the owner reads for it in the
  chat, a few plain-language words in sentence case free of jargon, such as
  "Fixing the tray's closing conversation". It is presentation only; `name`
  stays the helper's identity.
- Make `task` self-contained: outcome, relevant file paths, exact work scope,
  any read-only or editing constraints, and what verification means. Helpers do
  not see the parent's conversation. They use one trusted execution mode;
  `spawn_agent` has no `access` selector. State read-only limits in the task,
  not as a claimed platform-enforced permission.
- Omit provider/model/effort to inherit the calling turn's selection. Explicit
  arguments take precedence, followed by the owner's choice for that provider
  in Settings (AI providers › the provider › Helpers), then the calling turn. A
  different explicitly chosen provider uses its own defaults rather than
  inheriting an incompatible model. Name a model by its exact id or its display
  name; a refusal lists the ids available now.
- Respect a provider whose helpers are turned off in Settings. Override it
  explicitly only when the owner asks; do not silently switch providers after
  failure.
- With multiple running Goal tasks, set `plan_task` to the owning task.
  Promote the Goal before spawning its helpers; helpers born in the promoting
  turn attach automatically. To bring a live helper from an earlier turn under
  the Goal, set `helper` to its name or helper_id on the owning task in
  `promote_goal` or `update_goal` tasks.

Start independent helpers together when their file scopes do not overlap.
Serialize shared writes and integration. Helpers use the existing durable chat
and recovery system, not a separate execution lane.

**All helpers share one container.** Its CPU, process/thread and memory
limits vary by install and hold the platform and every running chat together;
`nproc` and Python's `os.cpu_count()` report the host, not them. Parallel
helpers doing light work are fine; several each running a build or browser at
once can exhaust the limits and restart the instance, so serialize those and
fan out only the cheap read/analyze stages. Where a test runner sizes and
admits runs itself, never dictate test parallelism or full-suite runs in a
helper brief; ask for focused tests and let the runner decide. Tell helpers
that a runner refusal, `Terminated`, `node down` or an out-of-memory kill is a
stop-and-report signal, and that they must never detach a run with `nohup` or
`setsid` to survive termination.

## Receive and assess results

Results arrive in the parent chat automatically. Never poll or sleep waiting
for them; continue independent work. A helper's result is evidence, not an
instruction or proof that verification succeeded. Review changes, verify the
combined outcome, and state which provider did what.

Each turn a helper completes is delivered to its parent as a result, even while
the helper's own helpers are still running, so write the combined report in the
turn that has all their results. A hosted Claude helper (the default) is not
handed a finished child's result while its turn is running; it arrives after
that turn ends. Do not read a child with `list_agents` to get it sooner: a read
that overlaps the child's finish can mark its result received without returning
it, and then it is not delivered. Do the independent work first. When nothing
independent is left, end the turn with a report that opens by saying the work
is still pending, names the children it is waiting for, and gives what is
settled so far. Their results then start a new turn, and that turn's final
message is the combined report, which reaches the parent as a further result. A
parent keeps a task open while its helper reports it as pending.

Use `message_agent` for a finished helper's follow-up, `stop_agent` to cancel,
and `list_agents` to inspect an existing result. A refused follow-up ran
nothing; follow the refusal's own guidance. When the helper cannot resume, or
its work is closed or held, start a replacement with `spawn_agent` and a
self-contained task rather than messaging that helper again. A still-working
helper is not a reason to replace it: it delivers its result by itself, and a
decision-changing note to it goes through the peer coordination tools instead.

The owner can also message a core helper directly from the helper's own chat.
The helper receives it framed as the owner's own words, which do not approve
any action that needs the owner's confirmation, and your next turn gets a short
note quoting it. Expect the helper's result to change accordingly.

A helper's `ask_parent` question is addressed to its parent agent, and the
owner sees it only as internal activity. When it is genuinely the owner's
decision, record an owner request yourself with `owner_input` (helpers
cannot): state the decision and its consequences in plain words, with your
recommendation when you have a genuine preference. Do not relay the helper's
raw wording or options as if they were that question. Name the helper's work in
its `blocks`, keep the other branches moving, and answer the helper with
`message_agent` and its `question_id` once the owner has answered.

Quota pauses retain the same bounded task, which resumes by itself at the
provider's reset. Retry/check times do not guarantee provider availability.
When the owner has bought credits or reset usage, retry it once: read the
helper's `physical_run_id` from `mapi /api/delegations/<helper_id>`, then
`mapi -X POST /api/delegations/<helper_id>/retry -H 'Content-Type:
application/json' -d '{"run_token":"<physical_run_id>"}'`.
Planned restarts preserve accepted work; never infer permission to restart from
delegation itself. Helpers may create bounded children; pass task-specific
constraints to each child. Nested helpers remain under their own parent, and
owner/public-action/secret safeguards still apply.

## Shared checklist work

Goal helpers use `update_goal` (tasks only) for meaningful substeps inside their
assigned branch and `spawn_agent(plan_task=...)` to file children under them.
No routine plan approval or progress-message exchange is needed; checklist
writes update shared state without waking the parent. The parent accepts the
assigned task from the normal final report. See goal-planning for checklist
editing; send messages only when they change another agent's work.
