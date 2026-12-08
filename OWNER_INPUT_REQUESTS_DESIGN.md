# Owner-input requests

Status: implemented. `ARCHITECTURE.md` ("Saved owner-input pauses")
summarizes what ships and points here for the contract.

## The contract

**Ordinary meaning.** An agent that needs its owner records what it needs and
keeps doing every piece of work that does not depend on the answer. When it has
nothing left that it may do, its turn ends and the owner is shown everything
still open, as one block in the message that ended the turn. Work that restarts by
itself (a timer, a helper result, a scheduled run) carries on around open
requests and may revise them.

**State owner.** One durable per-chat list of *input requests*. The agent edits
it; a turn end shows it; the owner (or, for a question, any participant that
can read the chat) answers it, request by request.

**Must never happen.**

1. An agent acts on something it asked about before the answer exists. Asking
   is not consent, an unanswered request is not consent, and an edited request
   does not inherit an earlier answer.
2. Output is hidden or dropped to make room for a question, or a request is
   offered before the turn that asked it has ended.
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

## Design: separate asking from showing

Two layers. The request rows are the one state; what the owner sees is a
projection of them, never a transcript block.

```
agent ──add/update/withdraw──▶ request list (durable rows)
                                     │  turn end: stamp shown_revision, push if new
                                     ▼
                         owner's block = projection of the open, shown rows
                         (chat detail / runtime `owner_requests`,
                          event `owner_requests_changed`)
                                     │  owner settles one or more, by id + revision
                                     ▼
                       rows answered ──▶ one continuation per settlement
                                         (carries `owner_answers`)
```

### Request list

Table `owner_input_requests`, one row per request:

| column | meaning |
| - | - |
| `id` | stable identity; answers, drafts, a secret's receipt and a restart's wait key on it |
| `chat_id`, `goal_id`, `created_by_run_id` | ownership |
| `key` | agent-chosen stable name, unique per chat among open rows and the only reference an agent passes; `add` with an existing open key merges exactly like `update`, so a retry or a post-compaction re-ask cannot duplicate, and an identical re-add changes nothing |
| `revision` | bumps on every *material* edit (prompt, fields, options, action binding) |
| `spec_json` | kind, prompt, context, fields (below) |
| `blocks_json` | Goal task ids and/or a plain-language description of the work that waits |
| `status` | `open`, `answered`, `withdrawn` |
| `answer_json`, `answered_revision`, `answered_by`, `answered_at` | the answer (option ids and typed text, apart) and the revision it was given against |
| `outcome_json` | how it was settled: withdrawal or resolve reason, and who settled it |
| `shown_revision`, `shown_spec_json` | the last owner-visible revision and wording; pending edits stay hidden until show |

The rows are the authority for what is asked and what the owner is shown; the
transcript records only what was answered (the `owner_answers` continuation)
and what the agent asked (its own `owner_input` tool call).

### Kinds

Every request has a `kind` (default `question`), settled on its own:

- `question`: options with immutable ids (`multiple: true` for several), free
  text always allowed; or free text alone.
- `approval`: `prompt`, two or three options, and `work_key`, the exact action.
- `restart`: no other fields.
- `secret`: `title`, `description`, sealed `fields` and the pre-authored
  consumer (`command`, `cwd`) or `preset: owner_credentials`; values go only
  to the `saved_secure_inputs` one-use consumer. `owner_input` is the one way
  to record it (`secure-input.py` keeps only `reveal` and `submit-saved`).

An option has a label and an optional description; there is no quiet close:
every answer reaches the agent.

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
vault, so it is not a request kind.

### Turn lifecycle

- **Asking does not end the turn**, for any kind, and shows nothing yet.
- **Shown at natural turn end.** A root run that completes stamps every open
  request's `shown_revision` in one writer command (`ShowOwnerRequests`,
  ordered against Stop), links a restart's one activation wait and a secret's
  receipt, and pushes the owner only for a revision not shown before. Nothing
  is added to the transcript. Nothing is shown while a barring card (a key
  card, or one saved by an earlier release) is pending; the requests reappear
  when it settles.
- **Once shown**, a request stays offered at its current revision until it
  closes: a reword during a later turn shows at once (stale answers are
  refused by revision); the push for it waits for that turn's end.
- **Stop** leaves rows open and shows nothing new; a failed or parked run shows
  nothing.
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
- **Owner message.** One steered into a running turn, or written while the
  owner was shown an open request, carries the open keys and the instruction
  to resolve, withdraw or update by key what it settled. The writer stamps
  "written past the requests" when it accepts the message; both paths read
  that stamp.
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

### What the owner is shown

`owner_input_requests.owner_requests` projects the open, shown rows: id, key,
kind, revision, prompt, context, options (ids and labels), `multiple`,
`action_key`; a restart's prompt from its wait's requirement; a secret's
labels and its receipt's status (`pending`, `consuming`). It is served on chat
detail and `/runtime`, pushed whole as `owner_requests_changed` on the chat
stream after every change that commits on the event loop, and invalidated on
the shell channel (`chat_wait_changed`, `chat_owner_input_changed`) from any
thread. It is empty while a barring card is pending; the event says so
(`hidden`), as detail and `/runtime` do with `pending_question_id`, so a view
keeps its drafts and files for those requests and rescues a draft only after an authoritative newer projection confirms closure. The interface draws it as one block
in the conversation, never saved (below).

Requests never bar a turn: every admission and recovery guard still reads
`pending_question_id` alone. Projections of "waiting for the owner" (drawer,
detail, runtime, app summaries, Goal handoff) read the rows
(`waiting_chat_ids`, `goal_waits_on_owner_requests`): an open, shown request
means waiting while no turn runs.

**Mute.** The owner can set the open block aside ("Not now", a quiet grey
text button left of Submit, shown only when the block has a Submit; set
aside, the foot reads "Set aside · Undo", Undo being the same button, whose
accessible name stays "Not now" with aria-pressed;
`POST /chats/{id}/input-requests/mute` with each request's id and the
revision the owner was shown). A muted request stays open, answerable and worded as
it was, and the agent is not told; it only stops needing the owner: the drawer's
marker, `owner_input_kind`, the chat and runtime handoff, app chat
summaries and the shell's `chat_owner_input_changed` all skip it
(`waiting_chat_ids`, `needs_owner`). The mute is one durable state per request:
`shown_spec_json._muted_revision` equal to `shown_revision`, served as
`muted: true` on its entry. Every newly shown revision replaces the shown
spec, so a reworded request needs the owner again, and a new request never starts
muted; a later turn end that shows nothing new keeps it and pushes nothing.
What the agent's own facts read (`shows_owner_requests`: an owner message
written past the block, a review or Respond chat's next move in Contribute's
review lifecycle) and Goal handoffs
(`goal_waits_on_owner_requests`) still count a muted request: muting changes
the owner's attention, never the agent's situation. A Goal whose every
waited-on request is muted keeps its `owner_input` handoff, marked
`muted: true`, and reads "Waiting (muted)"; the in-chat "Question waiting"
nudge counts only requests that are not muted.

**Where the block sits.** The server owns one `chats.owner_block_run_id` for the whole open block. Only the end-of-turn show step changes it, when a newly added or materially revised request becomes visible. It is not inferred from tool rows (compact transcript payloads can omit them), the open set, focus, the current tail, or any view-local memory. The block follows the last loaded segment of that run's reply, above its footer. If that reply is outside the loaded window, it falls back to the loaded window's end until paging loads the anchor; loading it preserves the reader's scroll place. A null anchor means the end fallback. Answering, closing, a quiet turn, an owner message and reload never move the anchor. A later show may re-anchor still-open requests; all tabs receive the new anchor, shown membership and wording together.

- **Shown projection.** `shown_revision` and `shown_spec_json` keep the previous owner-visible revision during a running turn. New requests and revised words appear at the terminal show step, including stopped or failed turns; startup finishes an interrupted show before that revision can be answered. `chats.owner_requests_version` orders detail, runtime and stream projections and advances on settlement and saved-card gating changes; an older response cannot confirm that a drafted request closed.
- **Answered records.** Each answer continuation stamps `owner_block_run_id` from the chat at submit time. Records appear in saved order after the last segment of that anchor's reply; a partial answer does not move the remaining block. Entries answered on the block grey out in a read-only record of the same size, with a quiet "Submitted" and a folded "asked, not answered here" line for entries not sent. Submitting keeps its geometry until the turn's first text; footer and opening rows share a slot below it. An unstamped legacy record keeps its saved position.
- **Closed without an answer.** An agent withdrawal or resolution writes a durable unanswered-only record, stamped with that same block anchor. Its folded "asked, not answered here" line survives reload and another pane; no tab-local aside trace is used. A secure-input trace shows its title, never secret values.
- **Temporary folding, not placement.** The live block folds while an owner message is queued/steering or the current run was started or steered by an owner message. A helper/Wait run does not fold it merely because an older owner message exists. Engagement (focus or a press inside the block) postpones folding under the owner's finger, but never changes position or history. After a run ends, a still-open block is live at the same anchor unless that run showed a new or revised request.
- **Draft rescue.** If another tab, participant or agent closes an entry with typed text or files, an authoritative newer projection confirms the closure before those drafts move to the message box. A stale response and a lost answer response cannot rescue a draft incorrectly.
- **Look.** Inside one thin rounded outline, raised a little above the page
  while it is open (an opaque edge brighter than the page, a faint wash in
  dark mode, a soft shadow; the record stays flat), each option is a numbered
  row between hairlines. The number sits in a chip of its question's shape:
  round for one choice (approvals and restarts included), square for several,
  where a chosen chip shows a tick and the entry says "Select all that apply".
  A chosen row's label turns bold and its chip fills with the text colour,
  never the accent. An agent's trailing "(Recommended)" is shown as a quiet
  tag after the label (display only: the stored label and the answer sent
  keep it). The owner's own reply is the last numbered row ("Something
  else…", or alone for a free-text question), with the paperclip at its end;
  sent with no file, the paperclip keeps its box but is not drawn. One
  neutral Submit button, 36px tall (a 44px target on touch screens), sits at
  the bottom right and says what it sends ("Submit 2 of 4 answers"). An
  approval's kind label is neutral, a restart is one option row, Restart now.
  While open, the prompt and every choice read in the text colour and what
  explains them (context, "Select all that apply", a choice's description,
  the reply's placeholder) in a grey mixed toward the text; sizes are shared
  with the record, which keeps its own quieter greys.
  A tapped choice takes focus itself, so it never raises a phone keyboard the
  owner had put away.
- **Pick or type.** On an approval, a restart and a one-choice question the
  answer is one picked option or the owner's reply (typed text and files),
  never both: typing or attaching clears the pick, and a pick sets a reply
  with content aside on one line, muted and struck, unsent ("Not sent: an
  option is picked. Type here to send this reply instead."); once the pick is
  sent or Restart now pressed, a reply set aside moves to the message box. A
  several-choice question takes picks and a reply together.
- **Files.** Each question and approval entry's paperclip is a `<label>` of
  one file input the chat view owns (`ownerAnswerFiles.jsx`), so the browser
  opens the chooser by its own activation, and a file chosen while the block
  moved, stepped aside or was drawn again (a phone's chooser puts the page in
  the background) lands on its entry by request id and revision, or in the
  message box when that entry can no longer take it. An open chooser holds
  the block. A chooser the browser closes by itself at once (within 300 ms,
  the window never losing focus: Chrome with a file dialog already pending
  out of sight) is said on its entry, with what still works.
- **Scroll.** While the owner works in an entry (a press or focus on it) the
  chat holds their place on that entry, so a reply streamed nearby, a helper
  result, or an entry added or settled around it never moves it on screen.
  Typing in an entry's box holds it even when the view was following; an
  answer sent from there hands the reply it starts back to following unless
  the owner scrolled since, as a picked answer keeps following. A
  return to the chat restores a hold on a block sitting mid-conversation
  rather than jumping to the newest text.

### Answering

One predicate guards every settlement (`offered`): the request is open in this
chat, has been shown, is at the revision the owner answered, and no barring
card hides it.

- `POST /api/chats/{chat}/input-requests/answers` takes
  `[{request_id, revision, selected: [option ids], text}]` and attachments,
  each naming the `request_id` of one answer it carries.
  The writer records the answers and appends one hidden continuation in one
  commit (`AppendPending.owner_answers`); it starts a turn or waits behind the
  running one. A submission naming a request no longer offered at that
  revision is refused whole (409 `request_changed` with the ids), before
  anything is written; a malformed one is 409 `answer_invalid`. The writer's
  own write is conditional on the revision too, so an agent's reword that
  commits in between refuses the submission the same way. A retry with the
  same `cid` is acknowledged (`status: duplicate`) without a second answer.
- Picks and typed text never mix: a pick is an option id, typed text is text.
  An approval is settled only by exactly one of its own option ids; typed
  text alone reaches the agent as a message and leaves it open. On an
  approval and a one-choice question a picked option is the whole answer:
  the panel sends a pick or the owner's reply (text and files), never both,
  and the server refuses both together (`answer_invalid`), so a reply never
  grants an approval; a multiple-choice question takes picks and a reply
  together. A restart
  takes text only (settling it without restarting). A secret is never
  answered here. A participant other than the owner may answer only a
  question, and attaches no files.
- Files are uploaded as for a message and go with a question's or an
  approval's answer: like typed text they answer a question and leave an
  approval open; a restart takes none. They stay on the continuation.
- The continuation's text states what was chosen, what was written ("their
  own words, not a choice") and which files came with each answer. Its
  `owner_answers` keeps, per answer, the request as the block showed it
  (`asked`: id, kind, prompt, context, options, `multiple`; never a secret's
  fields) and the picked option ids (`chosen`); `owner_unanswered` lists the
  block's other open requests at that moment. The transcript draws the
  answered block from these, where it was asked. A record without `asked`
  (saved by an earlier revision of this design) shows its picks and typed
  text compactly, with no Submitted foot.
- The owner may answer some requests and come back for the rest, any number
  of times.

### Not acting on a blocked request

A Goal task named in `blocks.tasks` cannot be completed while the request is
open, and a Goal cannot complete while one of its requests names one of its
tasks there. A request recorded while no Goal was attached has no `goal_id`;
such a request also fences a task edit of the chat's Goal that it names, and
counts as that Goal waiting on the owner once shown, but does not hold the Goal's
completion (known debt 3). `blocks.work` is a description only. Everything else
("do not act on what a request blocks") is agent policy; Möbius does not police
tool use.

### Sensitive kinds

**Asking.** `add` uses the existing validators (Approval card limits, sealed
`validate_request_spec`, `validate_consumer_spec`). A restart needs a
restart-loadable boot, one open per chat (refused when added; a restart request
that has none at a turn end is withdrawn there); a secret is refused in an
app-created chat. Kind, `work_key` and a secret's consumer are immutable;
changing the action means withdraw and add. Only a question can be resolved.

**Approval and claim.** Every check that could refuse an approval runs before
its `work_key` is claimed; losing the claim to a peer, or finding the action
completed, records nothing and returns the follower result. The claim layer
owns "an open approval exists only while this chat holds its claim": releasing,
completing or transferring a claim (deleting the chat included) withdraws its
approval in the same transaction (a platform withdrawal,
pushed to the owner's view after that commit), and completion
(`finish_agent_work` or `finished_claims`) is refused while the approval is
open or was closed without the owner choosing an option (any option: they are
the agent's own, so which one approves is the agent's to read). A completing
Goal detaches an open approval's claim, held for the answer unless in
`finished_claims`.

**Restart.** Each open restart request has one activation wait,
`activation-<request id>`, created at the turn end that first shows it and
refreshed in place by later turn ends (that run, the boot current then, the
paths a restart would load, whether unsaved edits would load too) until it is
pressed. The block draws it as one option, Restart now, beside a reply box;
the shared Submit sends a picked Restart now as a press, never as an answer.
`POST /api/chats/{chat}/input-requests/{id}/restart {revision}`
(owner only) approves the wait and answers the request in one commit and
dispatches only on that commit; a repeat finds the recorded press. Written
text settles it without restarting and withdraws the wait; so does a
withdrawal. A later ready boot settles an open restart request; a Stop
cancels an unpressed wait and the request stays offered. A press records the
answer record it is shown in (`recorded_in`: the record of answers sent from
the same block just before, while that is still the latest input and lists
the restart as not answered; otherwise none), and the chat detail draws it
there (`project_restart_records`), or on the activation continuation when it
was pressed alone, as "requested" until the restart happened. The activation
check settles a pressed request in the commit that marks its wait met or
failed (`stage_activation_settled`), so the press then reads as restarted
everywhere (`activated`, or `activation_uncertain` read as "Restart not confirmed" when no ready boot was seen; `pressed: true`), and a
repeat press after the restart still never dispatches. When a planned-restart
recovery already resumed the interrupted turn, the activation result is
queued ahead of later input and steered into that turn rather than dropped.

**Secret.** The turn end that shows it creates its one private receipt
(`SavedSecureInput`, keyed by the request id). Values go only to
`POST /api/secure-inputs/{chat}/{request id}/submit` with the
`request_revision` shown; the pending -> consuming claim delivers them at most
once, the consumer's fixed outcome answers the row and queues one
continuation. Cancel names the revision too. A running consumer cannot be
withdrawn; Stop settles one already claimed as outcome unknown.

**Following from another chat.** A shown question or approval is followable
with `wait_for_decision` under its request id: a saved decision is
registered when first shown and stamped when the request closes.

**Legacy and platform-authored cards.** Previously saved barring cards retain their settle paths. Platform-authored key-request, vault Unlock and shared-project deletion-confirmation cards still use the saved-card mechanism and end their turn; only an exact card tap authorizes their server-owned action. Moving those cards onto the request list is a possible follow-up. The proposal adds `owner_input_requests` and two `chats` columns; migration 0115 upgrades existing chats.

## Guarantees

| Guarantee | Mechanism | Test |
| - | - | - |
| Nothing is settled at a revision the owner was not shown | `offered` on every settlement path; the writer's own write asserts that revision (an answer, a reply left open, a press, a secret's claim or Cancel), and a platform withdrawal never overwrites an answer | `test_state_transition_table`, `test_stale_batch_refuses_whole_and_still_waits`, `test_an_answer_never_lands_on_a_reword_committed_after_its_check`, `test_a_secret_is_never_used_or_cancelled_past_an_edit_after_its_check`, `test_a_platform_withdrawal_never_overwrites_an_answer_committed_after_its_read` |
| Answering some requests leaves the rest answerable | answers per request id, no card to retire | `test_answering_some_requests_leaves_the_rest_answerable_now_and_again`, `test_partial_answers_leave_secret_and_restart_offered` |
| Two requests are told apart even with one prompt | answers keyed by request id | `test_duplicate_prompts_from_concurrent_edits_answer_by_id` |
| An approval is granted only by an explicit option | option ids and text apart; one id of its own options | `test_an_approved_action_completes_only_after_the_owner_chose`, `test_text_typed_beside_picks_is_kept_apart_from_them` |
| A restart is dispatched at most once | the wait's approval commits with the answer; a repeat finds it | `test_restart_now_dispatches_once_and_settles_the_request`, `test_restart_dispatches_once`, `test_a_press_whose_commit_never_landed_can_be_pressed_again_once` |
| A reply never grants an approval | on an approval and a one-choice question a pick is the whole answer; a pick with text or files is `answer_invalid` | `test_a_pick_sent_with_a_reply_is_refused_where_one_excludes_the_other` |
| A pressed restart reads as restarted once it happened (a press after Stop excepted; see Limits) | the activation check settles the press in the wait's commit | `test_the_ready_boot_a_press_caused_reads_it_as_restarted`, `test_a_press_after_answers_from_its_block_is_shown_in_their_record`, `test_attached_activation_is_steered_into_the_running_recovery`, `test_an_activation_carrier_that_was_not_queued_leaves_the_wait_owed` |
| One activation wait per restart request | wait id is the request id | `test_a_restart_request_binds_its_one_wait_to_the_boot_current_when_shown` |
| Sealed values delivered once, never recorded | one receipt per request, claimed once | `test_a_consumer_running_across_a_turn_end_is_shown_in_progress_and_runs_once`, `test_secret_value_stays_only_in_consumer`, `test_a_secret_is_never_answered_in_plain_text` |
| The owner is pushed once per new revision | `shown_revision` compared at turn end | `test_turn_end_notifies_only_new_revisions`, `test_an_unchanged_republish_does_not_push_again_but_a_revision_does` |
| No approval claim without its request | every check runs before the claim; a refusal after it releases it | `test_a_refused_approval_never_takes_the_claim`, `test_an_approval_refused_for_its_blocks_takes_no_claim`, `test_an_approval_losing_a_same_key_race_releases_the_claim_it_took` |
| An edit never loses a concurrent change or races an answer | edits are conditional on the revision and status they read | `test_an_update_racing_another_update_keeps_both_changes`, `test_an_edit_racing_an_owners_answer_never_overwrites_it` |
| A retry or re-ask never duplicates | same open key revises | `test_re_adding_an_open_key_revises_it_instead_of_duplicating` |
| Codex restores a request recorded mid-turn after compaction, once | the trusted hook reads the list at its call | `test_a_request_added_after_compaction_reaches_the_model_once_through_the_hook` |

## Limits and failure cases

- **Not covered.** A failed or parked run shows nothing; a process dying
  between the rows' commit and a turn end shows nothing at boot. Both are
  shown at the next completed turn. An app that opens a chat per run gets a
  fresh list per run. A legacy barring card in a recurring or app chat bars its
  later runs until settled. A change committed off the event loop (an agent's
  edit, a claim settled elsewhere) reaches open views through the shell's
  reconcile signal and their next runtime read, not the chat stream. A
  secret's sealed submit and Cancel accept any participant that can read the
  chat, as legacy sealed cards did (so an agent can submit a value it holds).
  A restart press starts no turn: it is drawn in the record of the
  answers sent with it or on the activation continuation, so a tab opened
  between a lone press and its restart shows nothing about the press until
  that continuation. A press made after a Stop cancelled its wait (or after
  the wait settled and its delivery was cancelled) restarts once, but nothing
  checks that wait again, so the press keeps reading as requested. A press's
  place in a record is drawn from chat detail, so a record that arrives on
  the live stream shows it among the requests not answered there until the
  next detail read (the restart's reconnect normally brings one). A file
  dropped onto a question entry is not taken by it
  (a drop on the chat goes to the message box); the paperclip and paste are
  the ways to attach. Rolling back across this change while secret requests
  are open is unsupported.
- **Covered.** Answers while a run is active; concurrent adds of one key; a
  lost `add` response retried; a turn end's commit failing (the next turn end
  shows them); a submission naming a revised request; caps on open requests
  and spec size; isolation between chats; Stop around the turn end.

## Known debt

Each item names the primitive that owns the behaviour and its structural fix;
judge later changes here against them.

1. **"Settled since your last turn" is a time cursor** inferred from run start
   times, and can over-report. Owner: the admitted-results primitive Waits and
   dependency results use (selected, admitted by id, receipted on success).
   Fix: a `reported_at` column feeding that tuple; needs its own migration.
2. **The approval claim commits before its request row**; a crash between them
   leaves a claim without a request until the Goal or chat lifecycle releases
   it. Owner: the claim layer. Fix: a staged claim in a savepoint committing
   with the row, removing the compensating release.
3. **No one definition of a Goal's requests.** A request recorded with no Goal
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
