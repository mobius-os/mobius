# Owner-input requests

Status: implemented. `ARCHITECTURE.md` ("Saved owner-input pauses")
summarizes what ships and points here for the contract.

## The contract

**Ordinary meaning.** An agent that needs its owner records what it needs and
keeps doing every piece of work that does not depend on the answer. When it has
nothing left that it may do, its turn ends and the owner sees one card holding
everything still open. Work that restarts by itself (a timer, a helper result,
a scheduled run) carries on around an open card and may revise it.

**State owner.** One durable per-chat list of *input requests*. The agent edits
it; the platform publishes it; the owner (or any participant that can read the
card) answers it.

**Must never happen.**

1. An agent acts on something it asked about before the answer exists. Asking
   is not consent, an unanswered request is not consent, and an edited request
   does not inherit an earlier answer.
2. Assistant output appears after a card in the same turn, or output is hidden
   or dropped to make a card terminal.
3. A secret value reaches the model, the transcript, a log, or this list.
4. A restart or approved action runs twice, or runs for a request the owner
   did not answer in its current form.
5. A request silently disappears: every request ends answered or withdrawn
   (with a reason), and the agent's next turn reports how it ended.

## Why a single card slot could not express it

`Chat.pending_question_id` is a single slot and the card *is* a transcript
block. Saving the block is therefore simultaneously "the agent asked", "the
owner can see it", "the turn ends" and "no other turn may start"
(`StartTurnBlockedByPendingQuestion`). Four meanings on one write is why task
A's question stops tasks B and C, why a scheduled run cannot ask, and why a
card cannot change after it is saved.

## Design: separate asking from publishing

Two layers. The lower one is the existing saved-card machinery, kept because
its guarantees are the ones needed for *showing* a card. The upper one is new.

```
agent ──add/update/withdraw──▶ request list (durable rows)
                                     │  at turn end, if anything is open
                                     ▼
                         one published card (transcript block,
                         save-before-broadcast, terminal by construction)
                                     │  owner settles all or some entries
                                     ▼
                       answers recorded on rows ──▶ continuation turn
                                                    (gets what was settled)
```

### Request list

Table `owner_input_requests`, one row per request:

| column | meaning |
| - | - |
| `id` | stable identity, survives every republication; drafts and answers key on it |
| `chat_id`, `goal_id`, `created_by_run_id` | ownership |
| `key` | agent-chosen stable name, unique per chat among open rows and the only reference an agent passes; `add` with an existing open key merges exactly like `update`, so a retry or a post-compaction re-ask cannot duplicate, and an identical re-add changes nothing |
| `revision` | bumps on every *material* edit (prompt, fields, options, action binding) |
| `spec_json` | kind, prompt, context, fields (below) |
| `blocks_json` | Goal task ids and/or a plain-language description of the work that waits |
| `status` | `open`, `answered`, `withdrawn` |
| `answer_json`, `answered_revision`, `answered_by`, `answered_at` | the answer and the revision it was given against |
| `outcome_json` | how it was settled: withdrawal or resolve reason, and who settled it |
| `published_revision`, `published_question_id` | which revision the owner has been shown, and in which card |

Rows are the authority for *what is being asked*. The transcript block is the
authority for *what was shown and answered at that moment* (history must keep
rendering exactly what the owner saw).

### Kinds

Every request has a `kind` (default `question`), each an entry of the one
card that settles on its own; the card shows a fixed per-kind header (agents
send none).

- `question`: options with immutable ids (`multiple: true` for several), free
  text always allowed; or free text alone.
- `approval`: `prompt`, two or three options, and `work_key`, the exact action.
- `restart`: no other fields.
- `secret`: `title`, `description`, sealed `fields` and the pre-authored
  consumer (`command`, `cwd`) or `preset: owner_credentials`; values go only
  to the `saved_secure_inputs` one-use consumer. `owner_input` is the one way
  to record it (`secure-input.py` keeps only `reveal` and `submit-saved`).

### One tool

`owner_input` with `op` `add`, `update`, `withdraw`, `resolve` or `list`,
naming a request by `key`. An edit returns what happened (`created`,
`revised`, `unchanged`, `resolved`, `withdrawn`, plus `released` for an
approval's claim) and the open list, with no guidance prose; `list` adds the
settled requests. Only the approval follower results (`held_by_peer`,
`completed`) carry guidance, since what to do instead is real output. The tool
description holds mechanics, `skill/core.md` the policy, and the per-turn
block only the per-turn instruction. The four retired card tools are refused
with a pointer to `owner_input` (dropped in the next release).

**What was settled** since the chat's last completed run (at most ten) is
reported at the next turn start, in `list` and after compaction: key, kind,
status, who settled it, and the answer, outcome, an approval's `option_chosen`
(true only for an explicit option of the answered revision) or the reason. The
rows, not the model's memory, are the source of truth.

**One exception: the key vault's `request_key`** stays its own tool. When the
vault cannot answer at once it saves a barring key card that ends the turn,
the only owner-card receipt that still does; its answer is checked against the
vault, so it is not an entry kind.

### Turn lifecycle

- **Asking does not end the turn**, for any kind.
- **Publication at natural turn end.** A root run that completes with open
  requests and no barring card appends one card holding all of them to its
  final message through `QuestionCommit` (save-before-broadcast), records it as
  `open_request_card_id` (superseding the previous list card) and stamps each
  shown row's `published_revision`/`published_question_id`. The card is
  terminal because the turn is over. A turn ending with nothing open, a later
  barring card or a transcript replacement retires the marker; the rows stay
  open for the next turn end. The owner is pushed only for a revision no
  earlier card showed.
- **Stop** leaves rows open and publishes nothing.
- **Background and scheduled runs** may record and revise requests, shown when
  the run ends; nothing holds their schedule or a wake. A delegated helper is
  neither offered the tool nor accepted by the route; it uses `ask_parent`.

### Keeping the list in view

The agent's context already holds what it asked; the platform re-sends the
full open list only where that context was lost, and is otherwise silent:

- **Turn start.** The settled section whenever there is one. The full open
  list only for a new provider context (no session id, a retired session, a
  session reseeded because it cannot resume, a branch's first turn) and for a
  session whose previous turn compacted (its transcript carries a
  `context_compaction` block, so a failed in-turn restore is repaired here); a
  resumed session otherwise gets at most one line naming the open keys.
- **Owner message.** One steered into a running turn, or written past an open
  card, carries the open keys and the instruction to resolve, withdraw or
  update by key what it settled. The writer stamps "written past the card"
  when it accepts the message; both paths read that stamp.
- **After compaction.** The full list and the settled section are restored,
  read fresh, beside the Goal brief (`compaction_context.py`): on Claude in the
  `SessionStart(compact)` callback, with the next root `PostToolUse` result as
  fallback; on Codex only through its `SessionStart(compact)` hook, in the
  request that continues the turn. If Codex did not discover the hook or its
  call failed, the list returns at the next turn start or on `list`. Until
  then a re-ask under the same key revises the open row and one with the same
  prompt is refused; a reworded re-ask under a new key would duplicate.

The injected copy is bounded (`context_budget`); cut rows are marked
`shortened` and the block then points at `list`, whose result is whole.
Helpers never receive the owner's list.

### Two markers

A barring card blocks turn starts through `pending_question_id` checks at
about fifteen admission and recovery sites, unchanged. A list card is *shown*
but does not *bar*: it has its own marker, `Chat.open_request_card_id`, read
only by the sites that project "waiting for the owner" (drawer, Goal handoff,
Goal settlement at turn end, answer acceptance), which take the card from the
request rows. It counts as waiting only while no turn runs, and hands a Goal to
the owner only when it shows a request of that Goal. Transcript-tail rebuilds
of `pending_question_id` skip list cards. Relaxing the barring guards one by
one was rejected: a missed guard would let a turn run past a real approval or
restart card, while a missed projection site only under-reports waiting.

An owner message, an answer or a platform continuation starts a turn around an
open list card; the card stays answerable during it and is superseded at its
end, when whatever is open is republished. Drafts key on request id and field,
so an unchanged request keeps its draft. A branch copies the card as inert
history with no rows, so the copy refuses answers.

### Answering

- The owner may settle some entries and leave the rest open for the next
  card. A question or approval answer closes the card unless a secret or
  unpressed restart entry remains, which stays usable there; a Restart now
  press or a secret outcome settles only its own entry.
- An answer to a card that is no longer current is refused (410) in the route
  and the writer; so is a submission naming a request that has moved on
  (`card_out_of_date`), whole, before anything is written. Save-only answers
  (`question-answers`) are refused for list cards: no turn would hear them.
- Typed replies keep the "treat as a message, not a choice" framing. On a
  list card the saved picks (`selected_options`) alone say what was picked,
  so typed text equal to a label stays typed; a multi-select question may
  carry picks plus typed text after them (`typed_after_picks`), never an
  approval or restart.
  `on_answer: "close"` applies only when every selection is a close option and
  nothing remains open.

### Not acting on a blocked request

A Goal task named in `blocks.tasks` cannot be completed while the request is
open, and a Goal cannot complete while one of its requests names one of its
tasks there. A request recorded while no Goal was attached has no `goal_id`;
such a request also fences a task edit of the chat's Goal that it names, and
counts as that Goal waiting on the owner, but does not hold the Goal's
completion (known debt 6). `blocks.work` is a description only. Everything else
("do not act on what a request blocks") is agent policy; Möbius does not police
tool use.

### Sensitive kinds

**Asking.** `add` uses the existing validators (Approval card limits, sealed
`validate_request_spec`, `validate_consumer_spec`). A restart needs a
restart-loadable boot, one open per chat (refused when added; a restart request
that has none by publication is withdrawn there); a secret is refused in an
app-created chat. Kind, `work_key` and a secret's consumer are immutable;
changing the action means withdraw and add. Only a question can be resolved.

**Approval and claim.** Every check that could refuse an approval runs before
its `work_key` is claimed; losing the claim to a peer, or finding the action
completed, records nothing and returns the follower result. The claim layer
owns "an open approval exists only while this chat holds its claim": releasing,
completing or transferring a claim (deleting the chat included) withdraws its
approval in the same transaction (a platform withdrawal), and completion
(`finish_agent_work` or `finished_claims`) is refused while the approval is
open or was closed without the owner choosing an option (any option: they are
the agent's own, so which one approves is the agent's to read). A completing
Goal detaches an open approval's claim, held for the answer unless in
`finished_claims`.

**Restart entry.** Its action is derived at publication for the publishing run
and current boot (part of the card identity), with its activation wait linked
in the card commit. A press is accepted only while this card shows the current
revision; it approves the wait and answers the row in one commit and
dispatches only on that commit, so a duplicate returns the recorded press.
After a failed press the interface re-reads the chat and says whether the
press was recorded, is still offered or is no longer offered. Written text
answers the row without restarting; a later ready boot settles an open entry.

**Secret entry.** The card commit creates one private receipt per request
(`SavedSecureInput`, reused by later cards). Values go only to
`POST /api/secure-inputs/{chat}/{request id}/submit`; the claim needs the
current card at the revision the owner filled in, and the fixed outcome answers
the row and queues one continuation. Submit and Cancel carry card id and
revision and are refused on a mismatch; a running consumer cannot be withdrawn.

The saved block (the data contract legacy compatibility rests on):

```json
{"type": "question", "question_id": "…", "response_mode": "continuation",
 "input_requests": true,
 "questions": [
  {"id": "<req>", "request_key": "tone", "request_revision": 1, "kind": "question",
   "header": "Question", "question": "How formal?", "options": []},
  {"id": "<req>", "request_key": "publish", "request_revision": 1, "kind": "approval",
   "header": "Approval", "question": "Publish the notes?", "action_key": "site:notes:publish",
   "options": [{"id": "0", "label": "Publish", "description": "…"},
               {"id": "1", "label": "Not now", "description": "…"}]},
  {"id": "<req>", "request_key": "restart", "request_revision": 1, "kind": "restart",
   "header": "Restart Möbius", "question": "Restart Möbius now? …",
   "options": [{"id": "<restart option>", "label": "Restart now", "on_answer": "close",
                "description": "…"}],
   "platform_action": {"version": 2, "type": "restart", "action_id": "platform-restart:…",
     "restart_option_id": "<restart option>", "requirement": {…}, "status": "awaiting_owner",
     "wait_id": "activation-<question_id>"}},
  {"id": "<req>", "request_key": "mail-key", "request_revision": 1, "kind": "secret",
   "header": "Secure input", "question": "Connect the mail service", "options": [],
   "secure_input": {"title": "…", "description": "…", "mode": "sealed",
                    "fields": [{"name": "api_key", "label": "API key", "type": "password",
                                "autocomplete": "off"}]}}],
 "request_states": {"<req>": {"status": "consuming"}}}
```

What one entry settled on its own is kept in `request_states[<request id>]`
and broadcast as `input_request_settled`.

**Legacy cards and saved data.** Barring Approval, Restart and Secure input
cards saved by earlier releases have no request row; they keep their marker,
block shape and settle paths, still bar turns and wakes, and a turn end
publishes nothing over one. Nothing is rewritten: `owner_input_requests` is a
new table and `chats.open_request_card_id` is migration
`0111_chat_open_request_card`, carried beside `pending_question_id` on chat
detail, `/runtime` and list rows (`requestCardId` in `chat_owner_input_changed`).

## Guarantees

| Guarantee | Mechanism | Test |
| - | - | - |
| A restart cannot be pressed after its card stops being current | press requires `published_question_id == card` at the entry's revision | `test_a_superseded_cards_restart_cannot_be_pressed_and_one_wait_stands` |
| One activation wait per open restart | a card that stops offering an unpressed restart withdraws its wait | same, and `test_replacing_the_transcript_returns_each_kind_to_the_list[restart]` |
| A sealed submission only for the current card | claim requires the current card at the shown revision | `test_a_secret_is_claimable_only_on_the_current_card_at_the_shown_revision` |
| Sealed values delivered once though turns run | one receipt per request reused across cards; no withdraw while consuming | `test_a_consumer_running_across_a_republish_is_shown_in_progress_and_runs_once` |
| An approval is granted only by an explicit option | selections re-bound in the writer; typed text leaves it open | `test_typed_text_on_an_approval_is_a_message_never_a_grant`, `test_the_writer_rebinds_selections_whatever_a_caller_sends` |
| A secret's Submit and Cancel only for what the owner saw | card id and revision checked in the route and the writer | `test_a_stale_tabs_submit_of_a_reworded_secret_delivers_nothing`, `test_a_stale_tabs_cancel_of_a_reworded_secret_cancels_nothing` |
| No approval claim without its request | every check runs before the claim; a refusal after it releases it | `test_a_refused_approval_never_takes_the_claim`, `test_an_approval_refused_for_its_blocks_takes_no_claim`, `test_an_approval_losing_a_same_key_race_releases_the_claim_it_took` |
| An edit never loses a concurrent change or races an answer | edits are conditional on the revision and status they read | `test_an_update_racing_another_update_keeps_both_changes`, `test_an_edit_racing_an_owners_answer_never_overwrites_it` |
| A retry or re-ask never duplicates | same open key revises | `test_re_adding_an_open_key_revises_it_instead_of_duplicating` |
| Codex restores a request recorded mid-turn after compaction, once | the trusted hook reads the list at its call | `test_a_request_added_after_compaction_reaches_the_model_once_through_the_hook` |
| A card stays answerable through recovery | the marker is a column | `test_recovering_a_later_wedged_run_keeps_the_card_open_and_answerable` |

## Limits and failure cases

- **Not covered.** A failed or parked run publishes nothing; a process dying
  between the rows' commit and publication invents no card at boot. Both are
  shown at the next completed turn. An app that opens a chat per run gets a
  fresh list per run. A legacy barring card in a recurring or app chat bars its
  later runs until settled. Stopping a chat while its key card waits leaves the
  requests it retired unshown until the next turn end. `wait_for_decision` on
  a list card resolves on any answer to it; a follower checks its own entry and
  is woken (superseded) on republication. Rolling back across this change while
  secret entries are open is unsupported (an old client would render one as a
  free-text question).
- **Covered.** Answers while a run is active; concurrent adds of one key; a
  lost `add` response retried; a card commit failing at turn end (the next
  turn end retries); a submission naming a revised request; caps on open
  requests and spec size; isolation between chats; fresh, `schema_0013` and
  pre-`0111` databases.

## Known debt

Each item names the primitive that owns the behaviour and its structural fix;
judge later changes here against them.

1. **The card is composed outside the writer**, so the writer refuses a stale
   composition and turn end retries a bounded number of times. Owner: the
   writer's card-commit command. Fix: a `PublishRequestCard` command composing
   from the writer's session with the pure `compose_card` (restart paths
   computed before submitting), deleting the staleness check and retry loop.
2. **A new card every turn**, because the card must be the transcript's last
   item; supersede and retire, a wait per card, receipts reused across cards
   and the "Asked questions" rows follow from it. Owner: the chat view. Fix: a
   projection of the open requests pinned after the transcript, with one stable
   per-chat card identity.
3. **"Settled since your last turn" is a time cursor** inferred from run start
   times, and can over-report. Owner: the admitted-results primitive Waits and
   dependency results use (selected, admitted by id, receipted on success).
   Fix: a `reported_at` column feeding that tuple; needs its own migration.
4. **Server and interface each compute what a partly answered card still
   offers.** Owner: the writer's per-entry settlement. Fix: per-entry
   settlement for every kind. Interim: the server publishes the still-offered
   request ids (chat detail, `input_request_settled`) and the interface reads
   them.
5. **The approval claim commits before its request row**; a crash between them
   leaves a claim without a request until the Goal or chat lifecycle releases
   it. Owner: the claim layer. Fix: a staged claim in a savepoint committing
   with the row, removing the compensating release.
6. **No one definition of a Goal's requests.** A request recorded with no Goal
   attached keeps `goal_id` NULL, and three readers treat it differently: it
   fences a named task edit and makes the Goal read as waiting on the owner,
   but does not hold Goal completion. Owner: the Goal attach path, where claims
   are already adopted. Adopting such requests was tried and set aside, because
   every simple rule mis-assigned a case: adopting all of them on attach gives
   a new or unrelated Goal requests it never asked; adopting by task id on
   resume cannot tell two stopped Goals that share a task id apart; linking by
   task id at add or update has to refuse ids shared by, or spread across,
   Goals, and an update from a turn with no Goal can still move a request's
   `blocks.tasks` to another Goal's task without moving its `goal_id`. A fix
   needs the request to name its Goal explicitly (or a turn to carry the Goal
   it works for) rather than inferring it from task ids.
