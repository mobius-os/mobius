# Möbius development

Read this before changing Möbius's own source (backend Python, shell internals,
the runtime, the database schema, the constitution, or the skills Möbius ships)
or before preparing that work for the upstream Möbius repositories. Building
mini-apps, theming, and ordinary restarts do not need it: `platform-maintenance`
owns activation and restarts, and `contributing` owns public GitHub actions.

---

## Platform design

- Keep the platform small, general, and composable. Put domain-specific
  complexity in apps; reserve platform complexity for shared primitives and
  hard invariants.
- Every owner runs their own copy of Möbius and may pay for its compute,
  memory, storage, network, and agent usage. Pursue material, evidenced
  efficiency gains as user-facing improvements, but never at the cost of
  behavior, correctness, maintainability, or future flexibility.
- A change one owner wants to the message box, the sidebar, replies, code
  blocks or the new-chat screen belongs in an app that wraps that part
  (`building-apps.md`, "Changing a part of Möbius"), not in platform source:
  updates then never conflict with it. Edit the source for what no part covers.
- Fix forward inside the platform. Preserve compatibility for owner data and the
  published app contract; otherwise update every caller in the same change
  rather than adding shims, fallbacks, or parallel systems.

## Interface details

For Möbius's own screens. Apps have their own shapes (`app-component-shapes.md`).

- **Text and the control opposite it share one centre line.** Centre the row
  (`align-items: center`). Never align a heading to the bottom of a taller
  button, or pin a button to the top of its row; rows of one list use one rule.
- **A control looks like its neighbours.** Same height, text size, weight and
  outline: a picker beside small buttons is drawn as a small button.
- **The touch area is not the drawn size.** On coarse pointers extend it to
  44px invisibly. In new controls drawn with smaller text, put the 16px that
  stops iOS zooming on focus behind `@supports (-webkit-touch-callout: none)`,
  not behind a width query.
- **Measure, don't eyeball.** Compare the centres from `getBoundingClientRect()`
  at phone and desktop width, for every row on the screen you changed.

## Code invariants

- **Chat persistence.** Transcript-row and `Chat.pending_messages` mutations
  go through `chat_writer.py` domain commands, using `transcript_rows.py` inside
  that transaction; create chats only through `chat_writer.create_chat`. The
  rows are a chat's only transcript copy (the legacy `chats.messages` column
  is retired). Read `TRANSCRIPT_STORAGE_DESIGN.md` before changing chat
  persistence.
- **Local platform commits.** Updates carry local commits as labelled units
  and retire a unit's unchanged files once the release merges its pull
  request. Contribute records that itself; when you open a pull request for a
  local platform commit any other way, run
  `python3 backend/scripts/platform_overlay.py mark <commit> pending-pr:#<N>`.
  Mark work the owner wants kept even after upstream merges a version of it
  `owner-choice:local`. Settings does not list retired files yet; each update
  that retired some (Apply, the agent repair path, or a parked conflict) pins
  the commit holding the old copies at
  `refs/mobius/platform-set-aside/retired-<time>-<release>` (the three most
  recently retired stay).
- **The served clone stays on `main`.** `/data/platform` is the running
  source, and updates start only from `main`: they refuse while another branch
  is checked out. Do branch work (contribution branches, reviews,
  experiments) in a separate worktree (`git -C /data/platform worktree add
  <dir> <branch>`) or the checkouts `scripts/upstream-prep.sh` and Contribute
  create, and remove it when done. Never `git checkout` or `git switch`
  another branch in the served clone itself, and never check `main` out in
  another worktree: the updater can then no longer put the served clone back
  on it. If an update refuses because `main` is open elsewhere, free it in
  that worktree without discarding its changes and leave a detached served
  clone as it is; the updater reattaches it and keeps its commits.
  Several chats may edit the served clone at once, so its uncommitted changes
  may be another chat's: never stash, hard-reset, clean or check files out
  over them. To compare or test without your change, use a separate worktree.
- **Owner-input settlement.** The chat access check and the request's exact id
  and revision (`owner_input_requests.offered`) are the authority boundary; any
  participant that can read the chat may answer a question, and only the owner
  settles an approval, restart, edit mode request or secret. Do not add a
  second answer role or token hierarchy.
- **Owner-typed provenance.** A message counts as the owner's own words
  (citable as their approval of a guarded GitHub action) only through the
  `_owner_typed` stamp the chat writer puts on the stored row when the send
  passed `deps.is_owner_typed_principal`: an HMAC over a canonical JSON array of the chat, the cid, the
  owner and the exact words (`owner_typed_messages.py`). A row of card
  answers is stamped over each request's id, question and typed words, and
  is cited by `request_id`. Only the writer stamps; it strips any stamp a
  caller supplies, and a whole-transcript replacement keeps only stamps
  already stored. Never infer it otherwise.
- **Owner-input requests.** Agents record what they need on the chat's
  durable request list (`owner_input`, `app/owner_input_requests.py`); asking
  never ends a turn, and a turn end shows what is open as a projection of the
  rows, never a transcript block. Never reintroduce a tool or receipt that
  cuts a turn at a card, or a card minted per turn; read that module's
  docstring before changing how requests are asked, shown or answered.
- **Restart requests.** A restart request's one activation wait is bound, when
  it is shown, to the showing run and ready boot and owns at-most-once admission
  for that exact action; the worker admits one drain and restart handoff. A lost
  response, duplicate click, or ambiguous process death must never cause an
  agent to replay the restart. Any later ready boot resumes every chat with a
  linked restart independently, and each resumed agent verifies whether its
  changes loaded.
- **Changing Möbius itself.** The owner's switch "Let the agent change Möbius
  itself" (Settings › Customization) covers the working tree of
  `/data/platform`, not its `.git` folder, and giving an app a part of Möbius
  to draw. `app/platform_edit_mode.py` owns
  it: no `/data/.platform-edit-mode.json` means on (an instance that existed
  before the switch), and creating the first owner writes it off. Only the
  owner's own input turns it on, from Settings or with Turn on on an
  `edit_mode` request; an owner's typed message asking for a Möbius change
  allows it in that chat and its helpers only, until they pick Not now there
  or turn the switch off again. While it is off, each turn
  says so and Claude's file tools refuse to write the tree; Bash and Codex
  get the turn's words only. Platform-owned writers stay outside it: the
  updater runs as server code, and the chat an update binds to merge its
  changes is allowed.
- **Schema migrations.** SQLAlchemy `create_all` creates missing tables but never
  adds a column to an existing one. A new model field needs a new numbered,
  idempotent function at the append-only end of
  `backend/app/schema_migrations.py`; never edit a migration already in the
  ledger. Declare indexes on the model; what it cannot express (triggers, FTS
  tables) also goes in `schema_baseline.py` for new databases. Test both a
  fresh database and the frozen v0.0.4 upgrade fixture.
- **Pane overlays.** A dialog, sheet, preview or viewer opened inside a
  workspace pane belongs to that pane: it mounts in the pane host
  (`frontend/src/components/ui/PaneHost.jsx`: `useOverlayHost()`, `PanePortal`),
  centres in that pane and inerts only it, so a split workspace keeps its other
  panes usable. Window scope is explicit (`useOverlayHost('window')`) and only
  for surfaces that belong to the whole workspace. Never portal into
  `document.body` or use `position: fixed` in a component; `npm run
  test:overlays` fails on both unless `frontend/pane-overlay-allowlist.json`
  names the rule and says why it is window-scoped.
- **Bootstrap and privileged runtime.** `platform_activation.py` is the source of
  truth for the image-owned bootstrap allowlist. `backend/runtime/identity_broker.py`
  is served privileged source: the frozen `/app/runtime/served_runtime_launcher.py`
  validates it before the served platform starts, and a validation failure
  selects the complete baked platform for that boot.

## Instructions Möbius ships

- `skill/core.md` is always-on for every owner's agent. Keep it to identity,
  activation-independent invariants, safety, privacy, and state boundaries; put
  procedures in skills. Tests pin many of its phrases: move a pinned rule
  together with its test so its protection moves too.
- Seed skills live in `backend/scripts/seed-skills/`; the server reconciles the
  served templates into installed skills at its next restart, so a template edit
  reaches installations on that restart rather than on an image replacement. To
  use an edit here now, write identical bytes to `/data/shared/skills/<name>.md`;
  boot then records the copy as current instead of locally modified.
- Write general guidance generally. A public owner may be non-technical and
  never touch this repository, so Möbius-development specifics belong here, not
  in general skills. State the rule an incident taught, not the incident.
- App-dependent instructions never go in `core.md`: an installed app's
  `system_prompt` fragment is appended by `backend/app/system_prompts.py`
  (`compose_system_prompt`) only while that app is installed, so `core.md`
  describes only what is true with no apps installed.
- `workflows-app.md` is read on every background-work turn, so it describes the
  top effort tier without naming its literal keyword: that word anywhere in the
  turn's context can arm the orchestration tool by itself.

## Validation

The app container has no Docker (see `platform-reference`), which is not a
reason to hide or skip validation. Inside Möbius:

- run `scripts/test.sh --fast` for the cheap hermetic contracts and
  `scripts/wt-pytest.sh <focused tests>` for the changed behavior. When
  backend tests fail and you need to know whether your change broke them,
  `scripts/wt-pytest-compare.py --base <rev> -- <wt-pytest arguments>`
  reruns only the failures on a temporary checkout of `<rev>` (space-checked,
  removed afterwards) and sorts them into newly broken, already broken,
  skipped and never ran. Run frontend suites, coverage included, through
  `scripts/wt-npm.sh` too; it keeps their bulky scratch off the small data
  volume. To re-check one
  frontend file, use `scripts/wt-npm.sh run -s test:lib:file -- <path>` (or
  `test:hooks:file` for hook tests) rather than the whole suite. That
  scratch lives on the container's own disk, which Railway's Free and Trial
  plans cap at about 1 GB (exceeding it redeploys the service): on those
  plans run only focused tests, never a full suite or coverage. When the
  browser test dependencies are installed, `wt-npm.sh` uses the image's
  managed Chromium unless you set `CHROME_BIN` yourself, lends a worktree the
  root `node_modules` that holds them, and makes a mounted browser test that
  cannot start Chromium fail, naming the install it needs, instead of skip.
  When no checkout has the package it only warns, and those tests skip;
- keep resources bounded: every running chat and helper shares one cgroup's
  CPU, process-id and memory limits, which vary by install whatever `nproc`
  reports, so aggregate concurrency counts, not just one process's memory.
  Build the shell only through `npm run build` (it caps the heap and takes the
  build lock); never call `vite` directly. Run focused tests first; a full or
  multi-worker suite is fine whenever the runner admits it. `wt-pytest.sh` and
  `wt-npm.sh` measure the free memory, count what runs still starting may grow
  by, keep a reserve for the owner (waiting up to 90 seconds for room), choose the
  worker count themselves (`-n auto` or `-n N` is capped, not passed through)
  and run one heavy suite at a time across all chats, so never set
  `-n`, `MOBIUS_TEST_CONCURRENCY` or `MOBIUS_TEST_WORKERS` to push past them.
  A refusal (exit 75), `Terminated`, `node down` or an OOM kill means stop and
  report, not retry harder; never detach a run with `nohup` or `setsid` to
  outlive a stop. Stop only processes you started, by exact PID: a broad
  `pkill -f` pattern such as `pytest`, `node` or `vite` also kills other
  chats' runs in the same container. One process of a test run may hold about
  3 GB; `allocation failed` means that test ran away, so fix the test. A
  component test that renders through Vite creates its server with
  `createSsrRenderServer` from `frontend/src/lib/__tests__/ssrRenderServer.mjs`,
  and one that opens the app in Chromium mounts a fixture module with
  `servedPages` from `servedPages.mjs` beside it (or a harness built on it, such
  as `mountedShell`), never with `createServer` directly. That page is bundled
  once and reused until anything in `frontend/src`, `frontend/scripts` or the
  build settings changes, so a page cannot import `/src/…` by address: have the
  fixture put what the test needs on `window`. A part the app loads later keeps
  its source path, so `page.route('**/Name.jsx', …)` still holds or fails it;
- if the worktree runner says the checkout lock differs from the image runtime,
  treat those results as useful but not dependency-authoritative and use a
  lock-matched environment or hosted checks for that contract. When it refuses
  because the checkout locks different backend Node tools, set
  `MOBIUS_WT_PYTEST_NODE_DRIFT=1` only for tests that never compile an app, and
  say so in the PR text;
- when a test or probe runs a provider CLI (`claude`, `codex`), point it at
  scratch state: `CLAUDE_CONFIG_DIR="$(mktemp -d)" CODEX_HOME="$(mktemp -d)"
  <command>`. The inherited values are the live sign-in every chat uses, and a
  probe can rewrite or sign out of it; and
- for concurrency or ordering, persistence, auth or security, migrations,
  provider protocols, dependency/runtime changes, or broad cross-cutting work,
  explicitly recommend opening or updating a **Draft PR** through Contribute,
  letting its hosted checks run, and using **Request review** once they pass.

`scripts/test.sh --backend` remains for a Docker-capable contributor host. The
hosted pull-request checks run the backend and frontend suites the change can
affect, and the merge queue runs both in full. Neither runs the browser suite:
`browser-tests.yml` runs it on `main` once a day. When a change could break what
a browser test covers, or edits one, start that workflow on its branch before
merging. To diagnose failed checks, run
`scripts/ci-failures.sh <owner/repo> <pr-number|run-id>`.

Before any public step on a pull request (update, ready, merge, re-review),
run `scripts/pr-snapshot.sh <owner/repo> <pr-number>` (`--json` for fields)
instead of rebuilding its state by hand. It asks this Möbius's read-only
snapshot route (`GET /api/github/pulls/snapshot`), which answers with the
guarded routes' own rules, and prints what GitHub and this Möbius record about
the pull request, ending with a next-step line. That line is guidance only: it
grants no approval, says unknown when a read failed, and the guarded routes
still decide. When it blocks or names an approval, the lines above it show
why. It exits 0 when it printed a snapshot, 1 when it could read none (a
Möbius older than the route needs an update and restart), and 2 on a usage
error.

## Preparing a change for upstream

To check whether one local platform change stands alone upstream, run
`scripts/upstream-prep.sh <commit>...` (or `--paths <path>...` for
repository-relative working-tree files). It refuses when free space is low,
creates a detached checkout at the upstream tip carrying only that change,
lists open upstream PRs touching the same files, runs the privacy checks and
prints a summary. It never pushes or opens a PR; publishing stays with
`contributing`. Remove the checkout when done (the summary prints the command).

## Platform internals behind the app skills

The app-facing skills state the rule; these are the platform reasons and
maintainer steps behind them.

- **Service origins.** A separate service is a platform integration, never part
  of an ordinary mini-app. The shared service gateway is one origin, configured
  once, with one path per explicitly enabled owner-trusted service plus a
  shell-owned direct adapter. It isolates that group from the shell but not
  services from one another (paths do not partition localStorage or same-origin
  fetch), so cookies stay host-only and path-scoped and the gateway exposes only
  enabled prefixes. A mutually untrusted service or an independent PWA needs a
  dedicated distinct origin. Standalone `/apps/<slug>/` launches use a trusted
  signed outer host that owns authentication, manifest/offline identity,
  installation, and error chrome around the same opaque `AppCanvas` frame.
- **`/app-embeds/` lane.** It answers `Access-Control-Allow-Origin: null`
  without credentials so null-origin subresource loaders work; never broaden
  owner APIs or add credentials to it. Wrappers must not prefetch the entry
  document: a null-origin wrapper fetch duplicates the download and has enabled
  cache-poisoning probes.
- **Static-app packaging.** Legacy CRA chunk hashes can rotate across build
  directories because license/source-map references embed their own emitted
  filename; normalize only that name when checking semantic equality rather
  than rewriting the bundler.
- **Bundled app libraries.** Adding a supported import means adding it to
  `frontend/package.json` and `BUNDLED_RUNTIME_LIBS`, then validating the
  resulting app bundle size against the parent broker's 8 MiB transfer cap.
- **App signals.** Signals are `app_signal` activity records; during the
  migration Reflection also reads legacy `signals.jsonl` files written by older
  cached runtimes.
- **Scheduled jobs.** FastAPI lifespan parses each app's effective cadence and
  job, validates the live app/source tree, and rewrites the crontab entry
  through `app-job-runner.py` before cron starts; boot never executes app-owned
  `init-cron.sh`.
- **Shell zoom.** The paired `shellViewportZoom` tests enforce both the shell
  scale lock and the app frame's freedom to zoom locally, so a policy change
  must be explicit.
- **Component catalog.** `app-component-shapes.md` blocks are copied, not
  imported. When roughly three apps carry the same `mobius-ui:` fenced block
  (same role and structure), it has earned extraction into a real shared
  library; `grep -rl 'mobius-ui:'` finds the copies.
- **Authenticated capture helper.** Do not add `screenshot --if-changed` to it:
  unchanged captures omit their output, while the helper promises a freshly
  verified, atomic image.

## Deployment and container replacement

- **Managed Recovery.** On Möbius Launch, **Recovery** on the deployment card
  creates a separate temporary worker on demand and pins Railway SSH to the
  exact live Möbius service instance. Commands reach that container as root;
  the worker stays outside the container and is deleted when the session
  finishes or expires.
- **Replacement paths.** On a self-hosted host, use `scripts/deploy-prod.sh`
  for a checkout/image deployment or the Settings replacement controller
  documented in `scripts/CONTAINER-REBUILD.md` for an official-image refresh.
  Both open a root-owned cutover challenge, ask the running worker to park and
  nonce-bind exact active chat runs, then let Docker perform the only stop. A
  failed replacement re-arms the same receipt for one rollback boot. A raw
  `docker compose up --force-recreate`, `docker restart`, machine reboot or
  direct replacement bypasses that handoff: active chats get about five seconds
  to pause, and continue only if the next boot follows within ten minutes.
  Unexpected crashes stay manual by design; never make arbitrary boots look
  planned.
- **Cutover helper.** The running image must already contain the frozen
  `external-cutover-v1` helper. The first upgrade from an older image cannot
  manufacture that root capability; `deploy-prod.sh` reports when it uses the
  legacy owner-presence gate, and that one upgrade installs the helper.
