# Platform maintenance

How backend edits load, how to make them durable, and how to repair a broken
shell. Read this before editing backend Python, changing the image userspace, or
asking for a server restart. Call this instance's API with `mapi` as the
constitution describes. Rarer topics (the container's Docker boundary, external
Recovery, host container replacement, file locations, and viewing apps directly)
live in `platform-reference`. Changing Möbius's own source also needs
`mobius-development`, which owns its code invariants, tests, and upstream
validation.

---

## Root authority

The normal Möbius agent has passwordless full root inside its own container by
default. Check the operator-controlled capability before root work:

```bash
sudo -n true
```

Use `sudo` deliberately when the task needs it. If that check fails, stop: the
operator disabled root with `MOBIUS_AGENT_SUDO=0`, and bypassing that choice is
not part of the agent's authority. Package changes made only in a running
container survive an in-app Restart, which reruns the boot in the same
container, but are lost when the container is replaced; see the dependency
steps below for making them durable.

---

## Choose the smallest activation action

Do not infer activation from the fact that a task touched platform source.
Review the exact changed paths and use the smallest matching action:

| Changed surface | Smallest activation |
|---|---|
| `/data/shared/theme.css` | Hot-reloads after the theme notification. No build or restart. |
| Mini-app source under `/data/apps/<slug>/` | Call `apply_app`; the compiled app live-swaps. No shell rebuild or server restart. |
| `frontend/src/` and other frontend build inputs | The watcher rebuilds the served shell, then `shell_apply_now` applies it. A normal save triggers this automatically; source arriving through Git needs a changed frontend file touched. No server restart. |
| `backend/app/*.py` | After compile checks, tests, and commit, one server restart loads the settled backend revision. |
| `skill/core.md` | A server restart refreshes the cached constitution for new agent sessions only; existing sessions keep their immutable prompt snapshot. Unless new sessions need the rule immediately, leave it pending for the next separately approved restart. |
| `backend/scripts/entrypoint.sh`, the exact `/app/scripts/*` bootstrap files it invokes, or `backend/runtime/` | Image-owned. Container replacement installs the official image for the release, which carries no local edit to these files: the edit stays in the checkout, inactive, and the update reports it without waiting on it. Batch and test the change, then prepare it as an upstream contribution; it takes effect with the release that contains it. |
| `backend/app/platform_boot.py` and the modules it imports (`platform_update.py`, `platform_activation.py`, `app_git.py`, `config.py`, and the rest of its import closure) | The pre-import update transaction runs from the image's baked copy, so a fix to it is not active at boot until an image containing it is installed. A restart loads only the served copy the running server uses. Do not substitute repeated restarts or bypass the image-owned startup and rollback checks. |
| `backend/runtime/identity_broker.py` | The one served privileged runtime file: one server restart activates a valid edit; an invalid one falls back to the baked platform for that boot. |
| `backend/scripts/pm-commit` | One server restart refreshes the installed launcher from the served checkout; no image rebuild. |
| `backend/scripts/seed-skills/` | One server restart applies the served templates to installed skills; untouched copies advance and edited ones stay for review. No image rebuild once the container runs an image that hands this job to the server. To use an edit immediately, write identical bytes to `/data/shared/skills/<name>.md`. |
| A skill an installed app ships (listed under `skills` in its `mobius.json`) | Edit the app's own file, `/data/apps/<slug>/<skill>.md`, then call `apply_app`. The copy in `/data/shared/skills/` is replaced from that file on the app's next apply or update; an edit made only there is overwritten (a "pre-install snapshot" commit in `/data` keeps the old bytes). |
| Other `backend/scripts/`, tests, docs, and platform-owned shared skill content | Takes effect on its next invocation or read. No server restart or image rebuild. An agent that already read old instructions cannot be rewritten in place. |
| A package needed by the current task | Install it into the running container first when safe. A new process can use it immediately; restart only when the already-running backend must load it. |
| `backend/requirements.txt`, lockfiles, `frontend/package.json`, or `Dockerfile` | These declarations do not activate a live install and do not require an immediate rebuild. They survive container replacement only through the release that contains them; see Dependencies below. |

### Verify activation without confusing image and source versions

`mapi /api/platform/status` names the remaining activation in
`activation.required_actions`, `needs_restart`, and `unfinished_update`.
Its `current_build_sha` is the immutable image revision, not the source the
running server imported. `served_sha` identifies that served source; local
reconciliation normally makes these revisions different. A server restart
cannot change the image revision, so never request one just to make these
values match. `image_build_applied` says whether the served source, including
committed changes that need no restart, contains the image revision (`null`
for an unstamped image); status and `mapi /api/version` report the same
answer. `false` with no update offered after a check means the image was built
outside the official releases; nothing needs doing. `/api/version` also reports
`serving_source` and frontend freshness. Use those owning facts to verify a
ready boot.

To ask whether one change is running, use
`python3 /data/platform/backend/scripts/is_it_live.py <commit>` (or `--paths
<path>...` for their committed state; `--json` for the structured report).
Updates rewrite local commit hashes, so it matches rebased and upstreamed
copies by content against the served `served_sha`, and groups the paths by
activation: restart-loaded files such as backend code and seed skills (live,
or a restart is still needed), frontend inputs (rebuilt automatically; it
reports the served bundle's freshness), scripts and docs (read on their next
use), and image or host work, which it names but cannot check. It also says
when the checkout itself lacks the commit, where a restart would not help.
Exit 0 means live, 3 means activation is still pending or unverified, and 4
means everything it can check is live but image or host work remains to verify.

### Dependencies — live first, durable second

1. Run `sudo -n true` once. Use `sudo` for apt or other system/global install
   locations, not for ordinary writes under `/data`, which must remain
   partner-owned.
2. Use the owning package manager to install only the named dependency, pinned
   to the intended version when possible. Do not run blanket upgrades or
   ad-hoc remote installers. Put Python packages in the active interpreter and
   Node packages in the active runtime dependency tree; a global Node install
   does not satisfy a project's imports. Verify the import, executable, or
   version. New processes can use the install immediately. A long-running
   backend needs one approved server restart only when it must load the new
   package itself.
3. If shipped platform behavior depends on the package, record the same
   resolution in the owning manifest and lockfile, plus the Dockerfile only
   when image wiring is needed, and contribute it upstream. These declarations
   are durability metadata, not an activation action: they reach installations
   through the release that contains them. Committed only locally, they never
   reach an image and never block updates.
4. An apt, pip or npm install outside `/data` exists only in the current
   container: the next image drops it. If an app or this instance still needs
   it, declare it in the same turn; an undeclared install is unfinished work.
   Use a setup step:
   `{"setup":{"steps":["restore.sh"],"apt":["poppler-utils (>= 25)"]}}`
   in the app's accepted `mobius.json` (ship scripts through `source_files`,
   then Apply) or in `/data/customizations/mobius.json` for the instance, and
   for a Store app, whose local manifest edits an ordinary Apply ignores.
   Debian packages go in `apt`. Python packages that an app's service or jobs
   import go in its `python` lock (`building-apps.md`). npm, other pip and all
   other installs need a step script. It starts with a `#!` line, gets `check`
   (exit 0 ready, 1 needs apply, 2 conflict) or an idempotent `apply`, runs as
   `mobius` from its manifest's directory (sudo as needed), and writes
   persistent output under `/data`. Version syntax belongs to the
   underlying manager; all `apt` entries are solved together by
   `apt-get satisfy`, never forcing removals. Restoration runs after readiness
   and update settlement on every boot and accepted declaration, and never
   holds up boot or updates. A Store app's setup waits until the owner allows
   the app's access request, which names it. `GET /api/setup` shows each step's state and the
   running one; `POST /api/setup/rerun` cancels it and starts a fresh pass.
   A root script can still disrupt the platform: this is restoration, not a
   sandbox.
5. Treat a container rebuild as a last resort, not an ordinary closeout step.
   Require it now only when the change genuinely cannot activate live, or when
   the partner explicitly asks to validate the image.

### Activation preflight — before any restart question

1. List the exact paths changed for the current task and whether a later owner
   action has already activated them.
2. Map every path through the table above. Do not propose an unnecessary
   restart for routine activation or substitute one for hot reload, app apply,
   shell rebuild, live dependency install, or container rebuild. An explicit
   partner request may still record a restart request without pending changes.
3. Batch every restart-requiring edit, test it, and commit it before asking.
   Do not restart between iterations or request a speculative restart.
   A restart loads the whole working tree, not only your commits: check
   `git -C /data/platform status` for uncommitted backend edits you do not own
   and, before asking, tell the partner which chat's unfinished work would go
   live with it.
4. For activation, name the exact change that remains inactive and why only a
   restart can activate it. If no change is pending, say so. For a
   constitution-only change, default to leaving it pending unless the partner
   needs the rule in new sessions now.

---

### Debugging the platform runtime

Use the existing authenticated diagnostics instead of adding temporary routes:

```bash
mapi /api/debug/status | python3 -m json.tool
mapi "/api/debug/memory?process_limit=20&allocation_limit=25" | python3 -m json.tool
mapi "/api/debug/logs?lines=50&chat_id=$CHAT_ID" | python3 -m json.tool
mapi "/api/debug/profile?seconds=15" | python3 -m json.tool
mapi /api/debug/sleep-status | python3 -m json.tool
mapi "/api/debug/sleep-history?days=14" | python3 -m json.tool
```

(`mapi` fills in auth + base URL.)

`status` is the cheap health view and deliberately omits variable-sized runtime
payload totals; its `runtime_memory.payload_sizing` field points to the detailed
`memory` report. Query flags on `status` do not enable payload sizing. Use
`memory` for processes, maps, runtime-owner payloads, GC diagnostics, and
optional allocation tracing. Add `deep=true` only when a GC object-type walk is
actually needed.

`memory` also carries `retained`: entry counts for the server's known long-lived
caches, the loaded-module and thread counts, and the interpreter's allocated
block count. Read it twice in one process's life before blaming a cache: a heap
that grows while the block count stays flat is the allocator's, not a cache's.
Each boot appends one line to `/data/logs/boot-timings.jsonl` (every startup
task and lifespan phase in order, with seconds), and every periodic cache pass
logs a `periodic cache pass:` line to the chat log with the cgroup
anon/file/kernel split before and after. Pages of the image's own files mostly
cannot be released from inside the container (they share the host's cache), so
the instance's own files, its database when a scan left more than a budget of it
cached, and the Python install it runs from are what a pass can give back.

`logs` tails the shared chat log (`/data/logs/chat.log`): chat-turn lines plus
the platform's own warnings, such as slow requests. The container's
raw stdout is not stored anywhere an agent can read. It also holds the
browser's side of slow chat openings: each opening that took 2 seconds or more
in a visible page writes a `Slow chat open:` line saying when the chat request
was sent and answered, how much shell code was downloaded, how long the main
thread was busy, and whether the saved copy or the server supplied the
transcript. Read these before blaming the server for an opening the owner
reports as slow; lines marked `in agent test browser` came from an agent's
capture, not the owner's device.

`sleep-status` answers "could this instance have slept right now, and what falls
due next?" without sleeping or stopping anything: the verdict, what blocks it
(live turns, open tabs and Connect or project streams, running jobs and builds,
cron jobs, an update step), the soonest chat wait, park, automatic update or cron
fire, and how long the instance has been idle. The shell reports the apps it
shows, not whether its page is visible, so any open tab counts. `sleep-history`
(`?days=14&tz=Europe/Berlin`) sums the recorded changes in
`/data/logs/sleep-transitions.jsonl` into minutes per day that it could have
slept; the server's once-a-minute wedged-run sweep writes a line only when a
verdict changes.

When the backend is slow or CPU-bound, `profile` samples every thread in-process
(py-spy cannot attach inside the container) and ranks the busy app frames and
stacks. It occupies one worker for the window, and one profile runs at a time.

Slowness is often bursty and gone before a profile starts. For that, turn on
the stall log: add `"stall_log": true` to `/data/tracing.json` (the opt-in
tracing file; it needs no collector or extra packages and works without
`"enabled"`) and restart. It then writes `/data/logs/stalls.jsonl` (one
rotation to `.jsonl.1`): requests slower to start responding than a long
database hold (`DB_CHECKOUT_WARN_SECONDS`, 2 s by default, counted from
arrival so a slow upload counts), event-loop stalls past asyncio's
slow-callback threshold (0.1 s), and long database holds. Routes that wait on
purpose (long-polls, waits) also appear as slow requests. An event that caught
busy threads links by `snapshot` to a line showing what they were doing at
that moment. `no_busy_threads: true` marks a late request while no thread was
busy: it was waiting, on an upstream, the client, or a lock, queue or future
inside the server, not on CPU or a blocked event loop. `false` only means some
thread was not in a known wait; it is not proof of CPU work. Records name route templates and
code locations, never concrete paths or query strings; `<unmatched>` means no
API route matched or routing had not run yet. Read it before reproducing a
reported slowdown.

Exercising owner requests programmatically (for a test, never to answer for
the owner): open requests never hold the chat, and each settles on its own by
id and the revision shown (`owner_requests` on chat detail): question and
approval answers go to `POST /api/chats/{id}/input-requests/answers` (option
ids in `selected`, typed text in `text`); **Restart now** is
`POST /api/chats/{id}/input-requests/{request id}/restart`; a secret's values
go only to its secure-input submit endpoint. Only a barring card saved by an
earlier release (an old chat's approval, Restart, secure-input or question
card) or a key card still holds the chat (409 `pending_question_open`); settle
it the way the card itself offers.

---

## Backend edits — restart to load, hand off persistence

The live backend is `/data/platform/backend/app/*.py`. Edits there take effect
on the **next uvicorn restart** and survive container restarts and image rebuilds
because `/data/platform` is the persistent served clone. The baked
`/app/platform-baked` tree is a read-only fallback, not the normal edit surface.

- A bad import keeps the edited tree from serving. Boot import-probes the
  persistent clone and falls back to the baked backend, leaving the local tree
  intact for repair. Always run `python3 -m py_compile <file>` before a restart.
  A commit that imports but whose server never gets ready is set aside the same
  way after two such boots in a row; `/data/logs/platform-boot.jsonl` records an
  `admit` refusal. The database or a full disk can cause this too: read "Database
  readiness" below before you edit source, and for the way back.
- A local fix is persistent but not upstream. Startup preserves installed source and local changes without fetching newer
  code. Explicit updates reconcile local changes onto the reviewed release;
  they can still conflict, and another installation will not receive a local fix. Ask
  whether it is a local overlay or needs a separate upstream handoff. Do not
  push or manage external repository workflow from inside Möbius.
- `/data/platform` is its own Git repository. The separate `/data` safety-net
  repository ignores `platform/`, so a bare `/data` commit never records
  platform source; never sweep platform source with `git add -A`.

### Backend-fix loop

1. Record the starting revision, edit `/data/platform/backend/app/...py`,
   compile every changed Python file, and run focused tests.
2. Commit only the exact paths you own with `PM_COMMIT_ROOT=/data/platform
   pm-commit --from <starting-sha> '<what and why>' -- <paths>`.
3. Run the activation preflight. For routine activation, ask only when the
   settled backend change is not live; an explicit partner request may create
   the request without a pending change. Explain that the restart interrupts active
   turns and may make service unavailable for tens of seconds, then record
   `owner_input` with `op: "add"`, `kind: "restart"` and a key.

   A restart request takes no other arguments, and recording it does not end
   your turn: finish your closing message (what is inactive and why only a
   restart loads it) and end normally. When the turn ends, the platform derives
   the exact committed, restart-loadable source and shows the owner the
   request beside every other open one, with one exact **Restart now** button
   plus a written reply. It never holds the chat and stays open until it is
   answered.
   Recording the request is not consent: never restart on your own, and never
   resolve the request yourself.
   Only the owner presses **Restart now**, which the platform dispatches;
   the answering agent never issues or replays a shell command. A written
   response continues the conversation without restarting. Do not use an
   approval request (`kind: "approval"`) or Codex's
   `request_user_input` for platform restart permission.

   Every chat that still owes activation and verification records its own
   restart request, even if another chat already shows one.
   Each request saves that chat's visible owner decision and post-restart
   continuation. These are separate chat handoffs, not duplicate restart
   executors: pressing any chat's **Restart now** requests one platform-owned
   restart (the platform admits one restart per worker), and a later ready
   boot resumes every still-registered chat independently. Each agent then
   verifies its own changes before completing its Goal. Record your own
   request, never a peer handoff instead: do not substitute a peer note,
   shared work claim, or monitor of the owner's decision for it. Stop or a written response cancels only that
   chat's activation wait; unrelated owner-input and recovery holds still apply.

   If the tool is absent, the same request is available through:

   ```bash
   python3 /data/platform/backend/scripts/mobius_control_mcp.py call owner_input --args-json '{"op":"add","kind":"restart","key":"restart"}'
   ```

   A refused request records nothing and is not consent; retrying the
   identical request is safe. If the running backend predates this operation,
   ask plainly and leave activation pending; never fabricate a card or park a
   process waiting for an answer.

   Never replay a restart after a lost response or uncertain outcome; that
   needs a fresh, specific selection. After the restart, the chat resumes on
   its own: verify that your changes loaded. A scheduled or background run may
   record a restart request but never waits on it, and may answer an existing
   card it can access.
4. If the edited tree fails to import, the baked shell stays available. Refresh
   and repair `/data/platform` there, or use external Recovery (see
   `platform-reference`) if the interface itself is unavailable.
5. Restart time varies with active work and boot time; the page reloads when
   healthy. Verify the fix in the original chat.

## Database readiness

Schema changes follow `mobius-development`. If `/api/ready` reports `reason: schema_mismatch` or
`database_initialization_failed`, the process has deliberately skipped its
writer, reconciliation, cron, and database supervisors. Recovery repairs the
database externally, then the partner approves one normal restart so boot can
verify the database and start those owners coherently. Do not hand-edit the
in-memory readiness verdict or try to start skipped owners piecemeal.

After two starts in a row that never got ready, the next one sets the running
version aside (an `admit` refusal in `/data/logs/platform-boot.jsonl`): it goes
back to the version before a just-installed update, or else serves the built-in
copy without the partner's local changes. A damaged database or a full disk
causes this as well as a bad version, so check `/api/ready`, free space and the
database before editing any source. When the source was not at fault, change
nothing in it: once the version now running is ready, one more approved restart
tries the one that was set aside. An update that was returned has to be
installed again.

Deleting chats, or a migration that drops data, leaves free pages in the
database file. A database created since this was added returns them by itself, in
small steps every hour. An older one keeps them until a `VACUUM` rewrites the
file once, which also turns the small steps on for good. That blocks every
writer and needs about twice the compacted database free, so it is never automatic.
`python3 /data/platform/backend/scripts/compact-database.py` reports what a
manual `VACUUM` would return, which is safe for an agent to run. `--vacuum` is for the
owner, from Recovery or a host shell with the service stopped: an agent runs as
a child of the service, so it cannot stop it and the script refuses while the
service holds the database.
