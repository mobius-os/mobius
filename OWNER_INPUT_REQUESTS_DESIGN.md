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
| `chat_id`, `goal_id`, `created_by_run_id` | ownership; the creator run is also where the question was asked (served as `asking_run_id`, which owns its one trace mark) |
| `key` | agent-chosen stable name, unique per chat among open rows and the only reference an agent passes; `add` with an existing open key merges exactly like `update`, so a retry or a post-compaction re-ask cannot duplicate, and an identical re-add changes nothing |
| `revision` | bumps on every *material* edit (prompt, fields, options, action binding) |
| `spec_json` | kind, prompt, context, fields (below) |
| `blocks_json` | Goal task ids and/or a plain-language description of the work that waits |
| `status` | `open`, `answered`, `withdrawn` |
| `answer_json`, `answered_revision`, `answered_by`, `answered_at` | the answer (option ids and typed text, apart) and the revision it was given against |
| `outcome_json` | how it was settled: withdrawal or resolve reason, and who settled it |
| `shown_revision` | the revision a turn end last showed (NULL: never shown); from then on the request is on the owner's block at its current revision, and a turn end pushes only a revision it had not shown |
| `shown_spec_json` | unused since rewords are shown at once (it held the wording shown while a reword waited for the turn end); kept until a table rebuild drops it |
| `muted_revision` | the revision the owner set aside ("Not now"); a shown request is muted exactly while it equals `revision` |

Rows are created by `record_request` (the agent's `owner_input` tool) and,
for a pull request's status approval, by `routes/contribution_reviews.py`,
which builds its platform-authored row directly with its creator run.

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
block only the per-turn instruction. The four retired card tools
(`request_question`, `request_approval`, `request_restart`, `request_secret`)
are gone: a call gets the generic unavailable-tool reply and saves nothing.

**What was settled** since the chat's last completed run (at most as many as
can be open, since one Submit can settle them all) is
reported in `list`, and at the next turn start and after compaction as many of
the latest as fit there: key, kind,
status, who settled it, and the answer, outcome, an approval's `option_chosen`
(true only for an explicit option of the answered revision) or the reason. The
rows, not the model's memory, are the source of truth.

**One exception: the key vault's `request_key`** stays its own tool. When the
vault cannot answer at once it saves a barring key card that ends the turn,
the only owner-card receipt that still does; its answer is checked against the
vault, so it is not a request kind.

### Turn lifecycle

- **Asking does not end the turn**, for any kind, and shows nothing yet.
- **Shown at every turn end.** One show step
  (`owner_input_requests.stage_turn_end_show`) stamps every open request's
  `shown_revision`, links a restart's one activation wait and a secret's
  receipt, and withdraws, with its reason, a request that can no longer be
  shown as asked. A natural end stages it in its own writer command
  (`ShowOwnerRequests`, ordered against Stop, also when the turn ends into
  queued input); closing a run (`FinishRun`: a Stop, a failed start) and
  boot recovery stage the same step. A turn that parks on a provider limit
  (`usage_limit`, `rate_limit`: possibly hours) has ended too (nothing runs
  until its resume, a new run, and its parked reply is the block site), so
  its natural end shows what it asked, except a restart request, which
  waits for the resumed turn's end to bind its wait to the run and boot
  that will verify it. A short automatic retry park (model capacity,
  memory, processes: a minute or so) shows nothing; a running turn would hide the block
  again at once. It turns long when the retry sweep gives up on it (busy
  model retries exhausted, an automatic resume refused: only the owner's
  Resume continues it); `sweep_reset_parks` then stages the same show step
  and push, as a limit park does. A memory park postponed again stays short
  and shows nothing. Boot recovery (`startup._report_unshown_owner_requests`)
  follows the same rule: a chat whose latest run is parked with an automatic
  handoff (the restart drain's park, an automatic retry, a limit park that
  retries) is left to the resumed turn's end, and a park that waits for the
  owner is shown without its run, never as stopped, so its restart stays
  unshown with no wait. Because the sweep refuses more than that projection
  (a retired legacy helper, app work queued since boot, a Goal hold), a
  restart park it hands to the owner is shown then too, its restart request
  still unshown, with no push beyond its restart notice. Only a natural end (a limit park included) and the
  sweep's give-up push a notification, and only for a revision not shown
  before and not muted. Nothing is added to the transcript. Nothing is shown while a
  barring card (a key card, or one saved by an earlier release) is pending;
  the requests reappear when it settles.
- **Once shown**, a request stays offered at its current revision until it
  closes. A reword of a shown request is shown at once: its
  commit bumps the projection clock, the view marks a draft for the old
  wording "Updated" and sends it only once edited, and an answer to the old
  revision is refused by revision while the refresh that refusal triggers
  already offers the new wording. A running turn hides the block anyway
  so only an owner engaged in it sees the change before the turn
  ends. A request not yet shown still waits for its turn end, which also
  pushes the reword.
- **Stop** leaves rows open and shows what the stopped turn asked. Stop answers once the runner has left memory and at once ends the stream and announces the run's end, but a runner that was working closes its run (which moves the block site to the stopped reply) in its own teardown, shortly after; until then the runtime read says `running: false` with `run_status: "running"`. The tab that pressed Stop keeps the block aside while its Stop is in flight and confirms the stop only once a runtime read shows the run closed (`STOP_CLOSE_READS_MS`), taking the moved site from that read, so the block returns once, at the stopped reply. A close slower than those reads still ends the turn (the stop was announced); only the site is not taken from them, so the block may sit at the previous reply until the close reaches the view. The Stop request itself times out, so a hung connection cannot hold the block aside. Another tab watching may draw it at the previous site until the close's reads reach it.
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
`links`, `whole`, `action_key`; a restart's prompt from its wait's requirement; a secret's
labels and its receipt's status (`pending`, `consuming`). It is served on chat
detail and `/runtime`, pushed whole as `owner_requests_changed` on the chat
stream and invalidated on the shell channel (`chat_wait_changed`,
`chat_owner_input_changed`) after every change. Every change bumps
`chats.owner_requests_version`, and that bump is what publishes it: one
`after_commit` hook publishes once the outermost transaction commits, in
whichever lane (the writer, an agent's edit, a claim settled elsewhere,
boot); a commit off the event loop hands the stream event to the loop that
owns the chat's stream. Every envelope (detail, runtime, the event, the
answer, Restart now and mute responses) is one `owner_projection`, which
reads the version before the rows, so rows may be newer than their version
but never older. It is empty while a barring card is pending; the event says so
(`hidden`), as detail and `/runtime` do with `pending_question_id`, so a view
keeps its drafts and files for those requests. A view applies only a newer envelope or a replay of the one it holds (`acceptedOwnerEnvelope`: never an older one, never a disagreeing one at the same version), so a request missing from an applied envelope is closed and a draft for it is rescued at once. The interface draws it as one block
in the conversation, never saved (below).

Requests never bar a turn: every admission and recovery guard still reads
`pending_question_id` alone. Projections of "waiting for the owner" read the
rows through one of two named readers, with no default, so every caller
chooses its question: `needs_owner_chat_ids` / `needs_owner` (attention: an
open, shown request that is not muted) and `owner_waiting_chat_ids` /
`owner_waiting` (lifecycle: an open, shown request, muted or not), plus
`goal_waits_on_owner_requests` for a Goal. Either means waiting while no
turn runs.

**Mute.** The owner can set the open block aside ("Not now", a quiet grey
text button left of Submit, shown only when the block has a Submit and
something left to answer, never beside the "Submitted" of a pressed Restart
now alone; set
aside, the foot reads "Set aside · Undo", Undo being the same button, whose
accessible name stays "Not now" with aria-pressed;
`POST /chats/{id}/input-requests/mute` with each request's id and the
revision the owner was shown). A muted request stays open, answerable and worded as
it was, and the agent is not told; it only stops needing the owner. Attention
readers skip it (`needs_owner_chat_ids`, and `requests_need_owner` over a
projection): the drawer row's marker (`owner_input_kind`), the chat and
runtime handoff, an app chat summary's `needs_owner` and the shell's
`chat_owner_input_changed`. The mute is one durable column per request,
`muted_revision`, the revision muted, muted while it equals the request's
`revision` and served as `muted: true` on its entry; a reword no longer
matches, so a reworded request needs the owner again at once with no
clearing write, a new request never starts muted, and a later turn end that
shows nothing new keeps it and pushes nothing. Migration 0132 copied the
earlier mute (kept in the shown spec) into the column, so a request muted
while a reword was pending but not yet shown needs the owner again, as any
reword does. Lifecycle readers still count a muted request
(`owner_waiting_chat_ids`, `owner_waiting`): an owner message written past
the block, a review or Respond chat's next move in Contribute's review
lifecycle, and an app chat summary's `awaiting_owner` (an app may keep a chat
alive on it). Goal handoffs (`goal_waits_on_owner_requests`) count it too:
muting changes the owner's attention, never the agent's situation. A Goal whose every
waited-on request is muted keeps its `owner_input` handoff, marked
`muted: true`, and reads "Waiting (muted)"; the in-chat "Question waiting"
nudge counts only requests that are not muted.

**Where the block sits.** The server owns the block's site: `chats.owner_block_run_id` (`block_site`) is the latest reply root that no longer runs. Whenever a run leaves `running`, it moves to that run, whichever path did it (a natural end, Stop, a failed start, recovery, supersession, or a park): a `before_flush` listener (`_move_block_site`) watches `ChatRun.status` leave `running` through an ORM assignment (a raw SQL close would bypass it). A parked reply counts: it never grows, because every resume starts a new run. A park's later steps (resume pending, notified, retired) and a late close of an earlier run never move it. Showing requests does not move it. Every move bumps `owner_requests_version`, since the site is part of the versioned projection and a view refuses an equal version that differs: a move left unbumped (the restart drain parking an answer's turn with every shown request answered) would leave a view holding the old site, and requests shown later would be drawn there. The bump is published only while shown requests are open (then the block moves on screen, at a natural end before `done`); otherwise the next read, which every view makes when a run ends, brings it. Boot reconcile's rebuild of `pending_question_id` bumps it too when it changes. Migration 0133 backfilled it from each chat's latest run that is not running. The view places the unpinned block after the last loaded row of that reply through one pure function, `ownerBlockPlacement`, that the panel, the traces, the nudge and the reply footers all read; a site with no loaded reply row (a run that failed before replying, a reply outside the window, none yet) is the end of the window. It never infers the place from its own run state, so a reload and a second tab agree. While the owner is in the block it stays at the reply it was pinned to.

- **Shown projection.** A request is on the block from the show step that first shows it (a turn end, a Stop or failed close, a limit park, boot recovery), at its current revision and wording from then on: a reword of a shown request is shown at once (above), a new request only at its turn end. Startup finishes an interrupted show before a new request can be answered. `chats.owner_requests_version` orders detail, runtime and stream projections and advances on settlement and saved-card gating changes; an older response cannot confirm that a drafted request closed.
- **Answered records.** One builder, `owner_record`, makes every owner record (the hidden continuation the transcript draws a settlement from): answers, a closure without an answer, a secret's settlement, and a Restart now press drawn on the record that shows it. Each carries one site, `owner_block_run_id`; records saved by earlier releases may also carry `answered_during_run`, which nothing writes any more and the view reads only when a record's site is not in its window. An answer's site is `validated_answer_site`: the block site, unless the view claims the reply it keeps the block pinned at (`answer_site_run_id`, sent only while pinned, by an answer and by Restart now alike) and that claim is a saved reply of this chat that no longer runs (finished or parked). Any other claim (unsaved, another chat's, still running, a legacy transcript) is recorded at the block site; placement never refuses an answer. Records appear in saved order after the last segment of that anchor's reply, before the block. An answered entry is drawn only as its record, from the commit that accepts the Submit: the answer response carries both the new projection (without the answered requests) and the record row, which the view commits together, so the record replaces the entries being sent at the same place and size (the foot's "Submitting…" becomes a quiet "Submitted"), and the block keeps nothing of them afterwards (no tab-local held answer). An answer given while a turn runs is saved in the queue and joins the transcript only when its own turn starts: until then the view remembers its record (`savedAnswerRecords`, from the response and from every read's `pending_messages`) and draws it at its place beside the transcript's rows, and only an accepted read with the record in neither the queue nor the transcript drops it. The block minimises on the press itself: from the press until the response, the block's one tab-local machine (`ownerPinReducer`) holds the ids being sent (`sending`); those entries stay drawn in place, greyed as their record is, and the unanswered entries fold into their trace line in the press's own frame, unless the owner is still in one of them. The trace of an unanswered neighbour at the block's reply sits in the row after the block from the press, which is where the record's saved `owner_unanswered` keeps it after the response and after reload, so nothing moves. A failed or refused Submit clears `sending`, and every entry is back as it was, with the error. A failure that is not a refusal (no response: a restart's drain, a dropped connection) first reads the chat once (its detail, with the transcript), as Restart now does, while the entries are still drawn as sent: only the answers' own record (the Submit's `cid`, in the transcript, or its continuation still queued behind a running turn) shows they were recorded; then the Submit counts as accepted (no "not sent" error, nothing left to resend) and that read's record is drawn for them at once. Requests that merely closed meanwhile (another tab's answer, an agent withdrawal) prove nothing: without the record the answers come back unsent, with the error. Those still open keep their drafts; the typed text and files of one that closed meanwhile move to the message box, as any closed request's do, since the read found them not saved. Only when that read itself fails (the outcome unknown) are the unchanged drafts of a closed request left out of the rescue, as answers that most likely landed. The entries being sent stay drawn while `sending` lists them, even after a newer list without them (the server publishes the list on the answers' commit, before the 202 that carries the record), and `sending` is cleared by the response whatever the view's state. A pane hidden meanwhile still applies the response's versioned list, so on return the answered requests never read as open; it reads the record then. A Submit from inside an unanswered entry keeps `sending` but does not fold (`folds: false`). The panel never draws an entry whose request the list dropped while it was being sent. A pressed Restart now and an entered secure input stay in the block, read-only, until a record in the transcript shows them (`recordedSettlementIds`), derived in the same render, so they are never drawn twice. An answer and Restart now picked together go out as one act, though the press is its own request after the answers are accepted: both are drawn as sent from the Submit (the press held with its `cid`), and until the server's projection has the press the view shows it in that Submit's record itself (`withPressesInRecords`), so the one card never splits into the record and the restart. A press made alone beside open questions stays in the block, its own record waiting, while the block still asks at that reply; once the block steps aside or moves on, the press stays where it was made. That is this tab's drawing only: a reload or a second tab draws the press's own record, above the block. Footer and opening rows share a slot below the block or its record. An unstamped legacy record keeps its saved position.
- **Closed without an answer.** An agent withdrawal or resolution writes a durable unanswered-only record, stamped with the block site. Its folded "asked, not answered here" line survives reload and another pane; no tab-local aside trace is used. A secure-input trace shows its title, never secret values.
- **A closed request keeps its trace until its record lands.** A projection without messages (a runtime read, the stream's `owner_requests_changed`) can close a shown request before any read brings the record the same commit wrote: an answer's commit publishes before its 202, and a withdrawal mid-run is read with the turn's end. The view keeps each request an applied, unhidden projection closed as a trace source (`closedAwaitingRecord`, read by `traceRequests`) until a record in the transcript names it, then forgets it (`withoutRecorded`), so the trace at the asking reply never blinks out and the reader never moves. The server writes a record for every shown request it closes, so each one lands; a request listed again is open again, and a barring card's hidden list closes nothing.
- **Trace lines are always labelled.** A question's trace (`AsideTrace`: one line per prompt, "Approval · " before an approval's) always sits under its own "Asked a question" / "Asked N questions" header with the question icon, even at a reply whose saved activity already shows its own ask step line: in a long reply, unlabelled lines read as stray text.
- **Temporary folding, not placement.** Every running turn hides the open block (an owner message, an answer, a helper result, a timer or a scheduled run alike); it returns at the turn's end. Engagement (focus, a press inside the block, its file chooser) keeps it visible and in place under the owner's finger, with a 30-second grace after leaving it, but never changes history. The pin is one reducer, `ownerPinReducer`: `released`, `pinned` at the reply where the block sits unpinned when a source engages, or `grace` there; its sources are the panel (focus or press, while the page is shown) and the chooser. A pin holds the requests the block drew (`holds`: the live ids at engage, and while pinned any the block draws since) and counts only while one of them is still open or on its way (`ownerPinHolds`, read by the placement, the answer-site claim and stepping aside alike), so requests asked after every one it held closed are placed at the server's site, never at an old pin (otherwise a Submit whose response a restart lost would leave a grace at the old reply, and the requests asked after the restart would be drawn there). Grace runs to a wall-clock deadline (`until`): its one timer is an effect that exists only while the pin is in grace and fires at the deadline, and a page shown again (`visibilitychange`, `pageshow`) checks the deadline itself, since a hidden page may pause timers; an engage after the deadline starts a new pin. An accepted Submit or a recorded Restart now press releases it (a completed answer is no blur to wait out) unless the owner is still in an unanswered entry. A touch that the browser takes for a scroll (`pointercancel`) is no press: it is withdrawn, returning to the grace it interrupted with the same deadline (`resumed`), and otherwise releasing with no grace. A hidden page counts as leaving the block (the chooser still holds it); shown again with focus still in the block, that focus continues a grace not yet past its deadline, and while a turn runs starts no new pin (the owner was away when it started). Reload starts released. The chat view is mounted per chat (`key={chatId}`), so none of this is scoped by chat id.
- **Draft rescue.** If another tab, participant or agent closes an entry with typed text or files, those drafts move to the message box as soon as an applied (newer, versioned) projection lacks it; an older response is never applied, so it cannot close anything. A barring card's `hidden` list closes nothing, and a lost answer response is not rescued while the read after it could not tell whether it was saved (it most likely landed); one that read found not saved is. Drafts restored on remount for requests no longer listed are rescued only after the first server projection applied since mount.
- **Look.** Inside one thin rounded outline, raised a little above the page
  while it is open (an opaque edge brighter than the page, a faint wash in
  dark mode, a soft shadow; the record stays flat), each option is a numbered
  row between hairlines (the block's own `owner-requests__opt` row from
  `optionRow`, not a question card's chip restyled). The number sits in a chip of its question's shape:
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
- **Approving several at once.** Two or more open approvals are drawn as one
  checklist where the first was asked (`approvalChecklist`): a square tick per
  approval, its prompt, three lines of context, its links and Details, which
  opens the rest of the ordinary entry under it (every option, the reply) and
  shows a longer context whole, holding the row's top still. A GitHub approval
  is its pull request's title and its size (`changes`: files, then lines added
  in green and removed in red); one that sends or allows something of its own (people asked, a note, files
  added) is `whole`: its text is never cut short. "Select all" ticks every approval with no answer yet, never one
  the owner declined or replied to, and never one that arrives later; Submit
  then reads "Approve 5 of 18". A tick is only a pick of that approval's
  approving option (`approvingOption`), so one press sends separate answers,
  each at the revision shown, settled all or none like any Submit; an unticked
  approval stays open. The platform cannot know which of an agent's options
  means yes, so a tick is offered only for exactly two options with one
  beginning "Not now"; any other approval keeps its full entry. An approving
  option in its own words ("Close #99") is written on the row before it is
  ticked. The record keeps the same rows.
- **Approving across chats.** While any chat has a shown approval that is not
  set aside, Notifications opens with one line saying how many wait; it leads
  to one screen (`ApprovalsScreen`) of them all, grouped by chat, with the
  same rows, Select all and one button. Only the owner reads the list
  (`open_approvals`); each chat gets its own submission through its own
  answers route, so one chat's refusal never holds back another's. What
  was sent stays in its place there, greyed, until the owner leaves the
  screen: sending changes words and shade, never a row's place or size.
- **Links.** A question or approval shows the pages it is about under its
  context, never inside a choice: the pull request in the work_key
  (`github:owner/repo:pr:number`), any named in full in the prompt
  (`owner/repo#number`), then the agent's `links` (https, or a `/shell/`
  page).
  `request_links` derives these when the entry is served, so requests asked
  before links existed have them too. Records keep them. A
  pull request the prompt names in full is linked in the prompt itself
  (`linkedPrompt`), so only the other links take a line of their own; in a
  checklist row the title therefore stands beside its tick, which it names,
  never inside the control.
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
  text alone reaches the agent as a message and leaves it open. When those
  words clearly choose, the agent settles it by naming the option (`resolve`,
  `settle_by_typed_words`): the server checks that the owner typed them, in
  their own session, on that request at its current wording, and shows them
  the line with the option they chose. A reply the owner types meanwhile makes
  that settlement fail. An app's approval and one that sends words in the
  owner's name (`tick_only`, saved on every platform card; a card without it is
  read as one) still need the tick. On an
  approval and a one-choice question a picked option is the whole answer:
  the panel sends a pick or the owner's reply (text and files), never both,
  and the server refuses both together (`answer_invalid`), so a reply never
  settles an approval by itself (a guarded GitHub action takes its words as a
  citation, `owner_typed_messages.py`, only when they approve; words that
  decline withdraw the card); a multiple-choice question takes picks and a reply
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
`POST /api/chats/{chat}/input-requests/{id}/restart {revision,
answer_site_run_id?}` (owner only; the site claim as for answers) approves the wait and answers the request in one commit and
dispatches only on that commit; a repeat finds the recorded press. Written
text settles it without restarting and withdraws the wait; so does a
withdrawal. A later ready boot settles an open restart request; a Stop
cancels an unpressed wait and the request stays offered. A press records the
answer record it is shown in (`recorded_in`: the record of answers sent from
the same block just before, while that is still the latest input and lists
the restart as not answered; otherwise the press's own hidden record, written
in its commit by `stage_press_record`), and the chat detail draws it there
(`project_restart_records`), as "requested" until the restart happened. A
lone press saved by an earlier release has no record and is drawn on its
activation continuation. The activation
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
with `declare_wait(decision=…)` under its request id: a saved decision is
registered when first shown and stamped when the request closes.

**Legacy and platform-authored cards.** Platform-authored key-request, vault Unlock and shared-project deletion-confirmation cards, and native AskUserQuestion, still use the saved-card mechanism (`pending_question_id`, `AppendPending`'s `answers`, `selected_options`, `question_id` and `require_answer_match`, and `apply_answers_to_last_question`) and end their turn; only an exact card tap authorizes their server-owned action. Moving those cards onto the request list is a possible follow-up. The proposal adds `owner_input_requests` and two `chats` columns; migration 0115 upgrades existing chats.

Legacy Restart cards (a saved `question` block whose `platform_action.type` is `restart`) are history only. Migration `0134_close_legacy_owner_cards` closed every open one: an unanswered `awaiting_owner` card became `expired` and its unpressed armed wait was withdrawn (a wait that had already seen its ready boot was left to deliver); a `restart_requested` or `deferred` card whose wait no longer runs took its outcome (`activated`, `activation_uncertain` or `expired`); a chat whose `pending_question_id` named such a card was released. No code creates, presses or replies to one any more: the send route answers 410 `question_state_changed`, and the view draws it read-only with its status label. One path remains: a pressed or deferred card whose activation wait is still pending is moved to `activated` or `activation_uncertain` by the ready boot that settles that wait, as before.

## Approvals an app asks for

An installed app asks for the owner's yes through one of its own agent tools
(`app/app_approvals.py`). The tool declares `owner_approval`; its service
answers a call with `needs_approval`, and the platform records an ordinary
approval row whose words are the app's, under a heading that opens with the
app's name. The row's `app_approval` mark binds the app's installed version, the
tool and the exact arguments. The next identical call from that chat uses the owner's answer once
(`owner_approved`, `stage_approval_spent`) and hands the service the proof.
The platform knows no app and no action here: what needs a yes, what to say
and what to do with it stay in the app. An agent's edit rebuilds the row
without its mark, so a reworded card approves nothing. Such a row takes no
work claim, because its action runs inside the approved call.

GitHub's own approvals (`routes/contribution_reviews.py`) use the same row, the
same check and the same one-time use, and add what only they need: words read
live from GitHub, a pinned account, and handing back a tick that certainly
sent nothing.

## Guarantees

| Guarantee | Mechanism | Test |
| - | - | - |
| Nothing is settled at a revision the owner was not shown | `offered` on every settlement path; the writer's own write asserts that revision (an answer, a reply left open, a press, a secret's claim or Cancel), and a platform withdrawal never overwrites an answer | `test_state_transition_table`, `test_stale_batch_refuses_whole_and_still_waits`, `test_an_answer_never_lands_on_a_reword_committed_after_its_check`, `test_a_secret_is_never_used_or_cancelled_past_an_edit_after_its_check`, `test_a_platform_withdrawal_never_overwrites_an_answer_committed_after_its_read` |
| Answering some requests leaves the rest answerable | answers per request id, no card to retire | `test_answering_some_requests_leaves_the_rest_answerable_now_and_again`, `test_partial_answers_leave_secret_and_restart_offered` |
| Two requests are told apart even with one prompt | answers keyed by request id | `test_duplicate_prompts_from_concurrent_edits_answer_by_id` |
| An approval is granted only by the owner: an explicit option, or their own words on it that the agent reads as one | option ids and text apart; one id of its own options; `settle_by_typed_words` verifies the words, the session and the wording | `test_an_approved_action_completes_only_after_the_owner_chose`, `test_text_typed_beside_picks_is_kept_apart_from_them` |
| A restart is dispatched at most once | the wait's approval commits with the answer; a repeat finds it | `test_restart_now_dispatches_once_and_settles_the_request`, `test_restart_dispatches_once`, `test_a_press_whose_commit_never_landed_can_be_pressed_again_once` |
| A reply never grants an approval | on an approval and a one-choice question a pick is the whole answer; a pick with text or files is `answer_invalid` | `test_a_pick_sent_with_a_reply_is_refused_where_one_excludes_the_other` |
| A pressed restart reads as restarted once it happened (a press after Stop excepted; see Limits) | the activation check settles the press in the wait's commit | `test_the_ready_boot_a_press_caused_reads_it_as_restarted`, `test_a_press_after_answers_from_its_block_is_shown_in_their_record`, `test_attached_activation_is_steered_into_the_running_recovery`, `test_an_activation_carrier_that_was_not_queued_leaves_the_wait_owed` |
| One activation wait per restart request | wait id is the request id | `test_a_restart_request_binds_its_one_wait_to_the_boot_current_when_shown` |
| Sealed values delivered once, never recorded | one receipt per request, claimed once | `test_a_consumer_running_across_a_turn_end_is_shown_in_progress_and_runs_once`, `test_secret_value_stays_only_in_consumer`, `test_a_secret_is_never_answered_in_plain_text` |
| A reword of a shown request is offered at once, never a dead end | its commit bumps the projection clock; `offered` checks the current revision | `test_a_reword_of_a_shown_request_is_shown_at_once`, `test_a_reword_during_a_run_is_answerable_at_once_and_the_old_wording_is_refused` |
| The owner is pushed once per new revision | `shown_revision` compared at turn end | `test_turn_end_notifies_only_new_revisions`, `test_an_unchanged_republish_does_not_push_again_but_a_revision_does` |
| No approval claim without its request | every check runs before the claim; a refusal after it releases it | `test_a_refused_approval_never_takes_the_claim`, `test_an_approval_refused_for_its_blocks_takes_no_claim`, `test_an_approval_losing_a_same_key_race_releases_the_claim_it_took` |
| An edit never loses a concurrent change or races an answer | edits are conditional on the revision and status they read | `test_an_update_racing_another_update_keeps_both_changes`, `test_an_edit_racing_an_owners_answer_never_overwrites_it` |
| A retry or re-ask never duplicates | same open key revises | `test_re_adding_an_open_key_revises_it_instead_of_duplicating` |
| Codex restores a request recorded mid-turn after compaction, once | the trusted hook reads the list at its call | `test_a_request_added_after_compaction_reaches_the_model_once_through_the_hook` |

## Limits and failure cases

- **Not covered.** A restart request asked by a turn that parks stays
  unshown until the resumed turn ends. Every park other than a provider
  limit (`usage_limit`, `rate_limit`) is short and shows nothing of its own:
  the automatic retries (model capacity, memory, processes), a planned
  restart's drain, a storage pause and a compaction recovery; the resumed
  turn's end shows what they asked. An app that opens a chat per run gets a
  fresh list per run. A legacy barring card in a recurring or app chat bars its
  later runs until settled. A
  secret's sealed submit and Cancel accept any participant that can read the
  chat, as legacy sealed cards did (so an agent can submit a value it holds).
  A restart press starts no turn: it is drawn in the record of the
  answers sent with it, or in its own. A press made after a Stop cancelled its wait (or after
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
4. **The chat cache is written piecemeal.** The transcript (on `done`) and the
   owner envelope (after the reveal) are cached separately, so a reload in
   between can open with the new reply and the old block site, and the block
   jumps once when the detail read lands. Owner: the chat runtime cache.
   Fix: persist the transcript and the envelope together from one read.
