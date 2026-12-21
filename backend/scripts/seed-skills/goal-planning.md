# Goal planning

Finish the read before material work on a new or resumed Goal. Bounded one-turn
work stays standard. Coordinators promote; delegated helpers never promote.
Honor owner opt-outs.

## The execution loop — read this first

A Goal is durable intent; execution attempts are separate. Resume its saved
record after interruption instead of replacing unfinished scope.

1. As coordinator, promote and record a small nested route. Parents verify;
   leaves work.
2. Run ready independent sibling leaves concurrently only when authorized and
   isolation avoids repeated input. Parallelism itself is not the saving. A
   helper files under the single running task; with several running, pass
   `spawn_agent` its `plan_task`.
3. Serialize dependencies, shared writes, plan revisions, and final integration.
4. Add discoveries beneath their owner; preserve unfinished siblings.
5. Work in-run. After verifying the outcome, call `update_goal(complete: true)`.

## Route and promote

Promote an observable outcome when durability helps across stages, turns,
discovery, parallel work, long operations, or restart risk and work can begin
now. This is judgment, not a keyword trigger. Recheck after owner choices,
implementation approval, or expanded scope.

Use the first-class `promote_goal(objective: "...", tasks: [...])` tool.
Promote before spawning helpers for this Goal, and pass `plan_task` when spawning.
Helpers spawned in the promoting turn attach automatically. To bring a live
helper from an earlier turn under the Goal, set `helper` to its name or helper_id
on the owning task in `promote_goal` or `update_goal` tasks.
Use the script only when the tool is absent. A refusal is an answer; do not
retry it through the script:

```bash
python3 /data/platform/backend/scripts/mobius_control_mcp.py call promote_goal --args-json '{"objective":"Outcome and completion condition"}'
```

### Write Goal text for the owner

The objective is a visible heading, not an execution brief. Use one short,
plain-language outcome: “Restore clear Goal handoffs”, not a list of building,
testing, activation and contribution steps. Put those steps and their
completion conditions in the checklist; keep the full requested outcome.

Successful completion is a signal, `complete: true`, not another summary to
write. Verify first; keep useful evidence in task results or the chat note,
and the current state in the chat summary, rather than repeating it at
completion. Write any chat-note block in your text **before** calling
`update_goal(complete: true)`: completing can end the
run's claim to be the live turn, and a block written afterwards may be
refused as stale. Communicate the outcome
once in your normal visible reply, including consequential limitations or
next actions; do not leave them only inside record details. Non-success
outcomes and deferrals still need their specific explanations.
Use normal sentences, spaces and paragraph breaks; never compress words
around numbers to save tokens. Existing records are not silently rewritten.

## Plan and work

Pass the plan to `promote_goal` as `tasks`, or send it later with
`update_goal`. Each task is `{id, title, depends_on?, parent_id?}`; a nested
task names its `parent_id`.

`update_goal` `tasks` edits the plan as one revision: a known id changes only
the fields you give, a new id adds a task. Finish one task and start the next
in the same call — `[{id: "inspect", status: "completed", result: "..."},
{id: "build", status: "running"}]`. Each call returns the revision and the
running and ready tasks, so there is no separate read. With no arguments it
returns the full plan: that is your overview. Your turn's brief shows other
tasks as id, title and status with `has_result`/`has_note` flags;
`read_goal(task=<id>)` expands any one task in full, with its ancestors'
constraints, children and prerequisite results. A helper's brief is its own
branch, and `read_goal` with no task re-reads it.

Statuses are pending, running, completed, blocked, failed, and cancelled.
Keep evidence in notes and results. Work deepest leaves.
Children inherit ancestor dependencies and make a parent **Ready to verify**,
not complete. Verify upward; cancelled prerequisites are settled. Plans may
change; outcomes may not. Settled tasks do not close the Goal. To work on a
retained unfinished Goal, pass its exact `goal_id`; this attaches the current
attempt to the original objective and checklist, rather than creating a
replacement. Naming a held Goal deliberately reopens it: do that only when the
owner asked to continue that work. This needs a later owner-requested attempt;
an automatic result or an old recovery cannot undo a hold. If attachment is
refused, preserve the Goal rather than minting a replacement. An unrelated
follow-up must remain separate. Terminal outcomes cannot reopen. A legacy interruption without recorded intent
is unknown, not evidence that the owner paused the work.

After promoting or attaching, re-claim this chat's earlier-turn action with
`claim_agent_work` and the exact same work key; older claims are not adopted automatically.

### Responsibility, handoffs and outcomes

Work in-run; turns are not a budget. An unfinished Goal remains your
responsibility until a truthful outcome or real handoff. Do not end merely to
refresh context, select the next task, or ask the owner to discover Unpause.

Waiting for an event and deliberately pausing work are different decisions.
Finish independent authorized work, then register the exact handoff below.
A blocked task or a promise to resume is not registration. `update_goal(defer)`
means a manual hold with **no automatic continuation** until a later owner
request; do not use it to mean “continue after this dependency is ready.”

- **Owner decision:** when a decision blocks one task, record it with
  `owner_input` at once, naming that task in `blocks`. Since a request holds
  only the tasks named in its `blocks`, keep working the other branches; do
  not hold questions back until nothing else can proceed.
  A task named there cannot be completed while its request is open, so the
  Goal cannot be completed while such a request is open; a request that names
  no task of this Goal (an offer at a handoff, or only `blocks.work`) does not
  hold completion, and an open approval's claim stays held for its answer
  after the Goal completes. Everything still open is shown together when your
  turn ends, and the answer resumes the same Goal. An answer covering only some
  requests leaves the rest open; keep going with what it unblocked.
- **Platform restart:** record `owner_input` with `kind: "restart"` after the
  activation preflight in `platform-maintenance.md`. Each chat owing activation
  verification records its own restart request, even when another chat will
  execute the restart. One later ready boot can resume every registered chat;
  a peer's card or promise does not register this Goal. Do not substitute a
  generic question or hold.
- **Helper result:** keep the Goal open for the helper's existing automatic
  result continuation; do not add a Wait or manual hold on top.

- **Owner action:** give concrete instructions, explain the dependency, then
  record a question or approval request naming the work it blocks. Its answer
  resumes the same work. For a task the owner must perform elsewhere, choices such as
  **Done — verify and continue** and **I need help** make it actionable. A
  `blocked` task only records the gate; it is not a handoff.
- **External work:** a durable Wait (read `waiting.md`) or a wake-enabled helper
  owns automatic continuation only when its actual condition/result can wake
  this chat; keep the Goal open for it and add no second Wait or hold on top.
  Never promise a wake for an unarmed condition or manual hold.
- **Another chat's decision:** finish independent work, then use
  `wait_for_decision(chat_id: "SOURCE_CHAT", question_id: "EXACT_ID")` on its
  already-shown question or approval request (or saved card). This is a real handoff for your exact open
  Goal, not polling owner action. Never duplicate the card, poll its transcript,
  or ask its agent to interrupt you. Results are facts, not transferred approval;
  held Goals keep them without reopening. A barring Restart or sealed-input
  card from an earlier release is not followable. Helpers report the
  dependency upward.
- **Another chat's claimed work:** if `claim_agent_work` or an approval attempt
  returns `held_by_peer`, follow that exact claim only when the response confirms
  this Goal's dependency was created. Then the owning chat's completion or
  release can resume this Goal; do not poll or ask its agent for an interrupt.
  A claim follows one shared action, not the other chat's entire Goal. If no
  dependency was created, report the blocker rather than promising an automatic
  continuation. A missing or failed source needs manual recovery, not a claim
  that healthy work is under way.
- **Deferred work:** an answered **Not now** defers that step, not every other
  authorized task. Record its reason, then continue independent work without
  retrying the declined action. Before deciding that nothing can proceed,
  reconcile the original outcome with the plan, findings and verification gaps.
  An all-green checklist is not evidence that omitted work is finished: add
  actionable omissions back to the plan, and distinguish resolved findings,
  investigations, intentional behaviour and exact approval boundaries. Do not
  expand authorization or invent work merely to keep a Goal open.

  A scoped deferral stays scoped: leaving one domain to a collaborator does not
  defer unrelated repairs, review coverage or verification. Continue safe work
  within the agreed scope. If the next useful step instead needs approval, use
  its approval request rather than treating absent approval as a request
  to hold the whole Goal. An explicit Stop or whole-outcome deferral still wins.
  Only when the owner chose to pause the remaining work, rather than wait for
  an event or decision above, call
  `update_goal(defer: 'What the owner put on manual hold and why', tasks: [...])`
  and end normally after finishing independent authorized work. When nothing
  independent remains, an answered Not now is that choice of a manual hold:
  defer without asking again.
  This records **On hold**, preserves the original outcome and checklist, and
  releases this Goal's claims without calling them completed. It does not stop
  your reply or require another question. Resolve existing helpers, open owner
  requests and undelivered Waits before holding; do not abandon a real handoff. A later
  explicit owner continuation resumes the same Goal. Never use deferral to
  conceal a crash, claim completion, or decide on the owner's behalf to stop.
- **Completed:** verify the original promised outcome: reconcile the owner's
  original request against the checklist, which can omit work. Update obsolete
  internal steps explicitly with a reason, without cancelling unmet requirements
  to fake success. Call `update_goal(complete: true, finished_claims: ["WORK_KEY"])`
  with only held work keys for exact actions performed; include final `tasks`
  edits if needed.
- **Cannot complete:** when the original outcome is genuinely unreachable,
  explain the obstacle, what you tried, partial results and what is missing.
  First seek an actionable owner choice as an owner request—access, a feasible
  alternative, accepting the limitation, or calling off the work. Keep the
  Goal open while that decision is outstanding. A temporary approval gate or
  outage is not capitulation. After that choice, record `cannot_complete:
  {reason: '...', efforts: '...', unmet_outcome: '...'}`; never silently narrow
  the objective or mark unachieved requirements successful.
- **Cancelled:** when the owner calls off or redirects the outcome, reconcile
  unfinished tasks honestly with reasons and record `cancel: 'Owner called off:
  reason'`. Cancellation is not successful completion.

Task edits and an outcome settle in one atomic revision: if refused, none is
saved. No outcome closes while helpers are active; non-success outcomes retain
explicit unmet-task reasons rather than converting them to green. A settled
checklist alone does not close the Goal.

A clean execution accidentally ending without an outcome, open owner request,
registered wake, or explicit hold gets one targeted settlement continuation in the
existing runner. It must not redo verified work, invent questions, narrow
scope, or burn unlimited turns. If that pass also fails to hand off or settle,
a visible technical recovery failure preserves the Goal; it is not **Cannot
complete**. Resource and restart recovery retain this bound. Continue
interrupted work when the owner asks or the platform sends an authorized
continuation. Stop, owner holds, and arbitrary crashes never grant automatic
continuation.

Never settle a Goal by stopping the chat: that presses this chat's own Stop,
ends your run at once and cuts off anything after it. Stop remains a
recoverable interruption, distinct from owner cancellation of the outcome.
Only when the owner explicitly asks you to stop, summarize, then honor it last with
`mapi -X POST /api/chat/stop -d "{\"chat_id\":\"$CHAT_ID\"}"`.

## One shared nested checklist

A Goal plan describes work, not agents or execution attempts. Create a task for a
meaningful outcome; several reviewers or retries may work on the same task.
Helpers assigned to a task can use `update_goal_tasks(tasks=[...])` to add and
update substeps within that branch, then file children under those steps with
`spawn_agent(plan_task=...)`. Prefix new task ids with the branch id to avoid
collisions. Helpers without a filed assignment have no checklist-write scope.

No plan-approval exchange is needed. Batch related checklist updates; they
update the shared state and UI without waking the parent. Send messages only
when a decision, blocker, finding or result changes another agent's work. Read
task details on demand instead of copying full plans into prompts or messages.

The assigning parent accepts its helper's boundary task after reviewing the
normal final report; the helper leaves that task unfinished, but may verify and
complete work beneath it. Only the coordinator settles the overall Goal. This
reuses ordinary result delivery, not another approval protocol.
