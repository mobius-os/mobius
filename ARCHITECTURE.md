# Möbius architecture

Read this first if you just cloned the repo. It maps the system so you can find the file that owns a behavior in your first hour. Every row was verified against the source on `main`; if you find a row that no longer matches the code, fix the row.

## What Möbius is

Möbius is a self-hosted PWA where one owner chats with an in-product AI agent to build mini-apps and modify the platform itself. The "agent" is a coding-agent (Claude Code or Codex) running as a subprocess inside the container; a chat message spawns a turn, the backend streams the agent's output back over SSE, and the agent can compile JSX into mini-apps, edit the shell UI, manage files, and schedule tasks. The whole platform runs in a single Docker container and installs on Android/iOS as a PWA.

The design has one line behind it: **low floor, high ceiling, no walls.** The agent is the product; everything else is substrate it operates on. Möbius bets on rising AI capability and inverts the usual defaults: **make the good path easy** — design, examples, prompts, and a clean script for any step that's identical every time — and **make the bad path harder but never impossible.** The owner can tell the agent to delete everything and it can; the net under it is the fallback floor, not a wall. **Code empowers the agent, it does not police it**: prevention lives in the instruction layer and learned memory, never in code-level validators or in removing a capability.

**Intelligence over scripts.** A script, validator, or fixed procedure earns its place only for the unambiguous and identical-every-time — pull a promoted recovery image, rebuild the served frontend, a deterministic migration. Everything ambiguous — why something broke, how to reach the last good state, fixing what another agent did — is the agent reasoning in context. Branching logic to cover cases, or bespoke machinery to detect-and-auto-handle a situation, is the tell that you're building the wrong thing: script the certain step, **instruct** the agent to run it (sharpen the prompt if it forgets), and trust intelligence for the rest. The only automation worth keeping is one a tool already ships (a real watcher, HMR) — never flimsy glue invented to avoid instructing the agent. **Recovery** is this made concrete: an on-demand external agent that cannot rewrite its own image but reaches and fixes the stopped target by reasoning about what broke, not from a menu of canned reversions.

### Design for the next change

**Solve at the core.** Prefer the smallest durable solution that fixes the
cause and improves the path the next related change will use. Avoid both
symptom patches and abstractions for imagined needs. If a reasonable change
feels awkward, treat that friction as evidence about the underlying design:
challenge and simplify it rather than adding a workaround. Revisit earlier
choices as understanding grows — consolidate, remove, and simplify.

**Fix forward.** Prefer a clean design and deliberate migration — even when it
breaks an old path — over permanent shims, fallbacks, duplicated logic, or
parallel systems. Preserve compatibility where it protects owner data or a
genuine external contract; otherwise update every affected caller and move
forward as one coherent system.

**Keep the shared foundation lean.** Every owner runs their own copy of Möbius
and may pay directly for its compute, memory, storage, network, and agent
usage. Treat meaningful efficiency gains as user-facing improvements. Pursue
material, evidenced gains without sacrificing behavior, correctness,
maintainability, or future flexibility. Keep the platform small, general, and
composable; put domain-specific complexity in apps and reserve platform
complexity for shared primitives and hard invariants.

The flip side: infrastructure the agent never sees — provider plumbing, the persistence actor, the streaming protocol, the navigation back-stack — gets whatever complexity makes it correct. Maximal expressive surface for the agent, ironclad substrate underneath.

**If you're an agent building Möbius, attend to this on every change.** You were trained on products for careless or adversarial users, where the job is to validate, sanitize, and prevent. Here the user is the owner and you are trusted. When you reach for a guard, a validator, or background auto-magic to prevent a mistake, stop and ask whether you're policing — or substituting brittle automation for intelligence. A change that fights this philosophy is a sign you're solving the wrong problem.

This split is why a section can read either "this is intentionally hackable, don't add a guardrail" or "this is load-bearing, don't touch it without reading the full reference." Both are true; which one applies depends on whether the agent sees the surface.

## Deployment — single container

```
Dockerfile (root)     Single-container image: frontend build + backend + CLI tools
docker-compose.yml    Self-hosted: Caddy (TLS) + app
├── caddy             HTTPS reverse proxy — forwards everything to app:8000
└── app               FastAPI serves the API + the frontend static files
```

The image bundles everything the agent needs at runtime (the Claude and Codex CLIs, Rolldown, Node) so the platform works out of the box. To join an existing Caddy setup instead of the bundled one, use `docker-compose.override.example.yml`.

### Frontend serving priority

`backend/app/main.py::_resolve_static_dir` selects the complete live build or
baked fallback **per request**:

```
/data/platform/frontend/dist/  ← preferred (the served platform clone's live build; persists across image rebuilds)
/app/static/                   ← fallback (baked into the image, current with git HEAD)
```

The frontend watcher owns atomic build publication; a shell rebuild does not
require a server restart. Live builds persist across image replacement. Verify
their freshness through `/api/version`; never delete the root-owned baked
fallback. Retained content-hashed assets keep already-open tabs usable after a
build swap.

### Security updates — who patches what

Möbius is meant to be self-hosted on a user-provisioned host — a managed platform (Railway/Render/Fly/PikaPods) or a raw VPS — so "apply a security update" splits into three tiers by who can even act:

- **Image userspace** — the Python wheels, npm globals, apt packages, and vendored mini-app libs baked into the image. They change through the declared constraint (`Dockerfile` / `backend/requirements.txt` / `frontend/package.json`) and the hashed Python lock in an upstream release; official container replacement installs that release's image, so a local-only edit to these inputs is kept in the checkout but never reaches an official image; updates report it and never wait on it. A live install in a running container serves the current task and lasts until the container is replaced; never `apt upgrade` / `pip install -U` a running container, which drifts it away from the reproducible image. An owner building their own image applies it with `deploy-prod.sh`. Full root is an honest default instance capability: the root entrypoint creates `mobius ALL=(root) NOPASSWD: ALL` before dropping privileges. `MOBIUS_AGENT_SUDO=0` is the coarse operator kill switch and ships with no sudoers rule. Changing either direction requires a clean recreation because an already-root agent could have installed persistent-in-container privilege paths.
- **Host OS userspace + the Docker engine** — outside every container; patched on the host (`unattended-upgrades` covers the OS packages; the engine is a separate host upgrade).
- **Host kernel** — *not in the container*; it shares the host's and cannot be patched from inside. On a managed platform the operator patches+reboots the kernel underneath you (the safe default for non-devops owners); on a raw VPS it's the owner's job, via `unattended-upgrades` + livepatch + a scheduled reboot window.

Two invariants follow. (1) **Möbius never patches the kernel from inside the container** — it only *surfaces* "host reboot pending / kernel CVE outstanding" to the owner; the platform/OS applies it. (2) **The in-container agent cannot recreate its own container** (the swap would kill its own process), so the shape is *propose-in* (agent scans → bumps → tests → commits) / *dispose-out* (a host-driven `deploy-prod.sh`, or blue-green, does the rebuild+recreate). Detection is the agent's leverage on every tier: `pip-audit` + `npm audit` + an image scanner (Trivy / `docker scout`) over the built image → triage → bump → test → deploy (tier 1) or surface a reboot window (tiers 2/3).

**The in-product updater owns source reconciliation, not the deployment control
plane.** `backend/app/platform_activation.py` is the single ordered contract
used by update preview, Apply/status, and the image-dependency fingerprint:

| Impact | Typical source | Activation |
|---|---|---|
| `live` | frontend source, tests, docs, compatible deployment reference source | frontend is rebuilt, source is read on demand, or existing external configuration remains authoritative |
| `server_restart` | `backend/app/`, `skill/core.md` | restart the FastAPI process |
| `proxy_reload` | `Caddyfile` | self-hosted host checkout + Caddy reload |
| `container_recreate` | `deployment/self-hosted-topology.required` or `deployment/railway-topology.required` | recreate services or trigger a managed deployment |
| `image_rebuild` | Dockerfile, dependency locks, baked scripts/supervisors | rebuild the image and replace the app container |
| `host_maintenance` | `deployment/self-hosted-helper.required` | update and act from the host |

Rules can be deployment-scoped: Railway does not pretend to reload Caddy, and a
self-hosted install does not pretend to apply `railway.toml`. Mixed updates keep
every applicable reason and order by the highest action. Settings shows this
impact before Apply and never offers **Restart to finish** for a higher level.
Ordinary changes to Compose, `railway.toml`, or host-helper source are compatible
defaults for new installs; a release advances the matching monotonic
`deployment/*.required` marker only when existing installations need an
external migration. Every marker advance is paired with its corresponding
monotonic revision in a fixed legacy Compose, Railway, or helper-source file so
an installation that skips the marker-aware updater also stops safely.
`Caddyfile` remains an immediate `proxy_reload` because it is live routing
policy rather than a container compatibility default. The full contract is
documented in `scripts/CONTAINER-REBUILD.md`.
The backend records external activation remainders but never invokes Docker,
Caddy, Railway, or host package/kernel tools. In-container sudo cannot make
those changes durable, and mounting a Docker socket would weaken the container
boundary rather than solve the ownership problem.

**lodash is pinned to 4.18.1 via `overrides`.** `@openai/apps-sdk-ui` pulls lodash transitively — only through its `Slider` component, which the shell does not import. The 4.17.x line sat unfixed against several advisories for a long stretch; 4.18.x restored maintenance and patched them, so `frontend/package.json` `overrides` forces the transitive lodash to 4.18.1 (`npm audit` is clean). As defense-in-depth, `frontend/src/lib/__tests__/appsSdkLodash.test.js` also fails if the shell ever imports `Slider`, which keeps lodash tree-shaken out of the shipped bundle regardless of the pin.

## Self-update model — `upstream` / `main`, preserve local changes on update

Möbius is the rare app whose own agent edits its live code: the in-product agent customizes its mini-apps (`/data/apps/<slug>`) and the whole platform repo (`/data/platform`, a real clone of `mobius-os/mobius`, including the frontend) while the platform runs. A deploy then ships a *new pristine version* of that same code. One small model keeps every such surface up to date without clobbering the owner's customizations and without a deploy ever silently dropping them.

**Mini-app updates are rebase-shaped.** Each updatable mini-app is a git repo with:

- **`upstream`** — pristine history (`A → B → …`). The exact bytes of each *released* version, committed only by the installer / image, never the agent.
- **`main`** — the owner/agent's edits (`X`), and what the surface actually serves. It sits on top of the `upstream` version it was last updated to.

So the repo is `A → X` (release `A`, then local edits `X`). An update fetches the new release and does exactly what a developer would:

```
record the new release as a new upstream commit:   A → B   (and  A → X  locally)
rebase the local edits onto it:                    A → B → X
```

The owner's customizations end up *on top of* the current release, as if they'd just been made against it. Mechanically: commit any stray working-tree changes onto `main` first (`app_git.commit_local`, so the merge has a committed base), advance `upstream` to `B`, then compute the three-way verdict with `git merge-tree --write-tree` (`app_git.merge_upstream`) and, when clean, write the merged tree back and replay it as a single-parent commit on the new `upstream` tip — rebase-shaped linear history (`A → B → X`) without ever running `git rebase`.

- **Clean merge** → the merged tree is replayed as a single-parent commit on the new `upstream` tip and the app recompiles onto the new code.
- **Conflict** (the release and the local edits touched the same lines) → an **owner-clicked agent chat** resolves it. The update attempt records the new upstream plus a durable receipt bound to every fetched source/static/icon/seed byte, and leaves live files untouched. When the owner chooses "Resolve in chat", apps materialize standard conflict markers (`start_conflict_merge`, a `git merge --no-commit --no-ff upstream`) for the agent to edit; the platform updater leaves the live tree untouched and writes the markers into its isolated candidate worktree for the resolver. Saving marker-free source records a *single-parent replay* — `--no-ff` points `MERGE_HEAD` at the upstream tip and the commit takes only that one parent, so even a resolved conflict stays linear (`A → B → X`), never the 2-parent commit a plain `git merge` would leave. The canonical installer then verifies the receipt and promotes source, bundle, static files, DB metadata, icon, seeds, cron, and skills through its normal lifecycle. If fetch/materialization fails after the source commit, the previous app remains served and the receipt survives for startup/user retry. Both app and platform conflicts are click-gated: the update surfaces `mode=conflict` / conflict paths or a Settings conflict state, and the owner chooses "Resolve in chat" before an agent turn starts. The owner never hand-merges; back out with `git merge --abort`.

**Store update batches run on the server.** "Update all" in the App Store posts the exact reviewed commits (`POST /api/apps/update-batches` with a client-chosen batch id; per app: `app_id`, `manifest_url`, `upstream_commit`, `source_digest`, `capability_digest`). `app_update_batches.py` writes one receipt per batch under `/data/app-update-batches/` before it starts work, then runs every entry through `install.install_requested_app`, the same path a single reviewed update takes. At most two entries run at once across all batches. Their Git transfers overlap outside every lock while leaving transfer workers for interactive installs. The other entries stay `queued`. Each local install then takes the lifecycle lock in turn. One entry's failure or conflict never stops its siblings. The Store follows progress with `GET /api/apps/update-batches[/{id}]` and the `/{id}/events` SSE stream, so closing the tab changes nothing. Retrying the same id attaches to the batch already running, never a second one. An app already updating in another batch is refused with `409 app_update_running`. A conflicted entry shows its resolver chat. It becomes `updated` once the accepted source contains the reviewed commit and no pending-update receipt remains. On shutdown the owner cancels running entries; each install settles its current pass before releasing its locks. A planned restart kills the process about 30 s after shutdown begins, so a restart during "Update all" usually leaves running entries to boot settlement, and queued entries become not applied. Recovery never replays an approval. Restart, cancellation and later refreshes all use one rule to decide whether an update landed. It is `updated` only if the accepted `source_commit` contains the reviewed commit and no pending-update receipt names that commit. A later update's receipt or a leftover pending directory doesn't count. It is `conflict` only if a pending-update receipt names that commit. Otherwise the entry is `failed` (`update_not_applied`). A failed entry keeps the installer's `error_code` and `retryable`. Finished receipts are kept for 30 days. If the receipts are unreadable, only batch updates are disabled (503); the next request retries the read, and the receipt files are left in place.

The platform clone fetches the selected target and fast-forwards when local
`main` is already contained in it. Otherwise it compares the final local and
upstream trees once, records the reconciled tree as one local commit on the
target, and keeps the previous local tip reachable for recovery. A conflict
stays in an isolated worktree while the old checkout remains served. Working
edits are carried through as a transient commit and returned uncommitted.

**Prepared updates swap at shutdown, or on their own image's boot.** An update
an agent resolves on the isolated copy (a committed conflict, or a predicted
overlap handed over with **Fix with an agent**) and every combined source-and-container
update are *prepared*, not applied: the answer is committed on the reviewed
release and recorded in `.platform-prepared-update.json`. The live checkout
keeps serving its snapshot, and nothing edited afterwards enters the update.
A restart-only update must pass the candidate startup check
(`restart_util.run_candidate_startup_check`) and is swapped in by the shutdown
drain: it pauses every chat, saves the live state as
one commit under `refs/mobius/update-late`, and points the checkout at the
prepared commit, crash-safe through the reconcile marker.

An update that needs a new image (for example new Python packages or agent
CLIs) is never swapped in by the outgoing container. The image owns its
packages, so only a boot of exactly that image activates the source it
requires: the entrypoint runs the image's own boot transaction
(`app/platform_boot.py`) from the baked checkout, not from `/data/platform`,
before the boot guard and the decisive import probe. On the target image it
swaps the update in; on any other image (a replacement the controller rolled
back) it returns a swapped-in update to its own saved `late` state, sets aside
anything made on the update since it booted under
`refs/mobius/platform-set-aside/`, and restores the bookkeeping the swap
replaced. The same transaction merges late edits back (in-progress edits
return uncommitted; a conflict parks on a frozen copy for one resolver chat,
and automatic chat resumes wait until it is merged) and finishes a swap
interrupted at any point. If the resulting tree fails its import probe, the
transaction returns it to the saved state and the server reports the update
failed. It publishes its `BOOT_PROTOCOL` for the running server, which lifts
the refusal of package-changing updates only when its own image, the rollback
target, understands the record it prepares.

The record of an image-requiring update is bound to its exact replacement (the
Railway operation, or an app nonce the self-hosted helper echoes) and settles
only when that operation reports success while the target image serves the
merged platform tree; until then Settings shows it as settling and refuses
other updates, and the owner may keep it explicitly if the controller is
unavailable. When the target image is already running, finishing takes a
restart, not another replacement. Starting an older image under source from a
newer release's packages (historical image-only rollback) is unsupported: the
boot refuses it. While an update is parked or prepared, Settings offers only
Finish update for it and plans for other releases are refused. A conflict with
the owner's own uncommitted edits during an ordinary Apply still finishes on
the live checkout under the reconcile lock.

**"Update available" is an ancestry question, not a version-string compare:** an update is available iff `upstream`'s tip is **not yet an ancestor of `main`** (a new release has not been incorporated). This is the content question — "does my working tree already contain this release" — that a `image_sha != recorded_sha` proxy can't answer on a customized instance, and it's what eliminates phantom "update available" rows after a deploy that changed nothing the owner hadn't already.

### Baked boot infrastructure is outside the served clone

`protected-files.txt` names the root entrypoint, sudo configurator, and
restart-ledger supervisor. These files are copied to `/app`, remain
root-owned/non-writable, and are never imported from the mutable
`/data/platform` clone. The image has one boot path and contains no recovery
daemon, alternate boot mode, control-plane token, or recovery worker.

`identity_broker.py` is the one privileged module allowed to run from served
source. Before any served backend starts, the frozen
`/app/runtime/served_runtime_launcher.py` validates that exact broker path. A
failure selects the complete baked platform for the boot; it never combines a
served backend with a frozen broker. The launcher, `runtime/restart_ledger.py`,
and any newly added runtime module stay image-owned.

### Where each surface stands

| Surface | Repo | On the model | Engine |
|---------|------|------------------|--------|
| **Mini-apps** (`/data/apps/<slug>`) | `.git` per app (installed apps; agent-built bespoke apps have no upstream to track) | yes — whole source tree on `upstream`, single-parent replay, so **multi-file apps update cleanly** | `backend/app/app_git.py` + `install.py` |
| **Platform** (`/data/platform` — backend *and* frontend) | `.git` | yes — clone-native `git fetch origin`, then fast-forward or merge the final trees once into an isolated candidate (off-tree conflict handling, import probe with rollback); ancestry availability (`origin/main` not yet an ancestor of local `main`) | `backend/app/platform_update.py` |

Mini-apps use **one** small tree-aware engine (`app_git.py`): `record_upstream` commits the *whole source tree* on `upstream`, `merge_upstream` verdicts a clean-vs-conflict via `git merge-tree`, and a clean apply records the merged tree as a **single-parent** commit on top of `upstream` (linear `A→B→X`). Mini-apps are thin callers of that primitive — they pass their own source tree. The platform (backend + frontend, one served clone) is clone-native instead: it uses `git fetch origin`, a provably lossless fast-forward when possible, and otherwise compares the final trees once rather than replaying historical local commits. Mini-app update discovery is different: the new release lives in the remote catalog, so a local ancestry check can't see it; `update-check` fetches the candidate commit and compares its package with the recorded `upstream` (see *Update discovery* under the manifest section). There is no per-surface protected-file scaffolding.

## Backend (`backend/app/`)

FastAPI app. `main.py` is the factory (CORS, rate limiting, routers, static serving). `routes/__init__.py` is a crash-tolerant import scaffold: every router is loaded through `_load(name)`, and an import failure returns a 503 stub instead of killing uvicorn. To add a route, write the module under `routes/`, expose a `router`, and register it in `routes/__init__.py` (both the `_load(...)` line and `__all__`), then mount it in `main.py`. (One documented exception: `routes/chats.py` exposes a *second* router, `app_chat_router` (`/api/app-chats`), which `main.py` imports and mounts directly because `_load` returns only each module's primary `router`.)

### Core app + chat runtime

| File | Role |
|------|------|
| `main.py` | App factory: CORS, rate limiting, origin-owned standard headers and document CSP selection (`_SecurityHeadersMiddleware`), router mounting, static file serving, and `GET /api/version` identity |
| `response_policy.py` | Validated origin sources plus the shell, embedded-chat, opaque app-frame, packaged-document, and published-site policies shared by direct and proxied deployments |
| `frontend_watcher.py` | Polling watcher that auto-rebuilds the served frontend clone (`/data/platform/frontend`) on edit — debounced `vite build`, atomic `.dist-next`→`dist` swap |
| `config.py` | `Settings` via pydantic-settings; reads `.env` |
| `database.py` | SQLAlchemy engine, pool instrumentation, `SessionLocal`, `Base`, and `get_db`; contains no schema history |
| `schema_migrations.py` | One append-only schema/data migration runner, its durable ledger, and mapped table/column inspection; holds only migrations above the upgrade floor, whose published code is target-branch frozen. A new database gets the baseline, then those migrations, then the floor IDs |
| `schema_baseline.py` | The schema the models cannot declare (chat search entries and their FTS5 index, transcript and identity triggers) for new databases, and the boot check that reinstalls a missing transcript trigger |
| `data_floor.py` | The upgrade floor: the floor release, its frozen ledger IDs and a read-only check that refuses an older database whenever `app.main` is imported outside the server, and as the first step of lifespan (COMPATIBILITY.md) |
| `startup.py` | Two-phase boot: process/database preflight first, then writer/reconciliation/database supervisors only after migrations and mapped-shape checks succeed |
| `models.py` | ORM tables: `Owner`, `Chat`, `ChatRun`, `App`, `PushSubscription`, `Notification` |
| `schemas.py` | Pydantic request/response models |
| `auth.py` | bcrypt hashing, JWT creation/decoding, Fernet encryption |
| `deps.py` | FastAPI auth dependencies: `get_current_owner` (owner-only), `get_current_owner_or_app` (owner + app token), `get_principal`, `require_app_permission`, and `reject_cross_site` (CSRF) |
| `compiler.py` | `compile_jsx()` — calls the Rolldown adapter to compile a JSX string into an ES module |
| `providers.py` | `BaseProvider` adapters (`ClaudeProvider`, `CodexProvider`) + the `PROVIDERS` registry; identity/auth/env shaping for the SDK runners (`build_env`), and `get_skill_path()`. |
| `claude_sdk_runner.py` | Claude SDK turn runner; passes `cli_path="/usr/local/bin/claude"` so interactive chat and cron turns use the same pinned binary. A person's mid-turn message is read at once: it cuts Claude's thinking, writing or web call, and moves running commands and app tools to the background, where they finish and hold the turn open (`_ResponseProgress`, `NativeContinuationTracker`) |
| `codex_sdk_runner.py` | Codex SDK turn runner (Thread/TurnHandle + steer). A person's message that a running command would hold up moves the reply to a new provider turn; the command keeps running (`ActiveCodexTurn.notifications`) |
| `codex_appserver.py` | Small helper module: `codex_sdk_runner.py` imports its one surviving function, `_extract_bash_command`, which pulls the bash command string out of a shell tool item. The SDK runner does its own event/tool classification locally. |
| `chat.py` | `run_chat()` background task: spawns the turn, publishes events, routes persistence through the actor |
| `chat_writer.py` | Single-writer chat-persistence actor — one thread owns the DB session + a FIFO command queue; ALL transcript-row / `Chat.pending_messages` mutations route through it (do not write those records directly) |
| `chat_queue.py` | Per-chat queue lock + turn-end `drain_and_release` / `promote_pending_messages_locked` + the `TerminalDisposition` state machine; the awaited bridge between `chat.py` and the writer actor |
| `broadcast.py` | `ChatBroadcast` per-chat in-memory event bus; decouples the turn runner from SSE clients |
| `events.py` | Pure data transforms accumulating streaming events into the persisted message structure |
| `compaction.py` | Cross-provider chat compaction (portable plain-text summary; native SDK compaction is within-provider only) |
| `runner_registry.py` | Runner lifecycle registry shared across chat backends |
| `pending_questions.py` | Shared `PendingQuestion` dataclass for AskUserQuestion interception (split out to break the `questions`↔runner import cycle; the registry itself lives in `questions.py`) |
| `tool_summaries.py` | Tool-input summary strings (shared by SDK + subprocess paths) |
| `tool_sources.py` | `normalize_tool_sources()` — normalizes provider web-search results into bounded `{title, url, snippet}` metadata stored on WebSearch blocks and rendered once in the message-level Sources row; an iterative count/depth budget and HTTP(S)-only URL gate keep provider payload cost fixed before SSE or persistence |
| `restart_util.py` | `restart_this_worker()` — arms a daemon SIGKILL fallback, drains, then publishes the restart request the root-owned poller accepts (an unpublishable request ends the boot with SIGKILL instead); shared by `/api/admin/restart` and `/api/platform/restart` so the two restart paths can't drift. Pairs with uvicorn's `--timeout-graceful-shutdown 10` (entrypoint.sh) — without a bound, an open chat SSE stream held graceful shutdown open forever and the container never cycled (6ac51b0) |

### Mini-apps, storage, files

| File | Role |
|------|------|
| `install.py` | Atomic install + update lifecycle for mini-apps from a manifest |
| `pending_update.py` | A Store update parked on a conflict: its receipt under the app's `.git`, the resolver's private checkout beside it, and clearing both once the resolution is installed |
| `app_skills.py` | Shared skills an app's manifest declares: the post-install sync into `/data/shared/skills` with its ownership sidecar, and deactivate/restore/purge across uninstall and recovery |
| `git_transfers.py` | Git clones and fetches into private staging on their own small pool, outside any app lock; one shared transfer per commit; `OriginMismatch` refuses a source that is not the app's origin |
| `app_update_batches.py` | Server-owned reviewed update batches: durable per-batch receipts, concurrent entries through the single-update path, restart settlement from app rows |
| `app_git.py` | Per-app git repo (`/data/apps/<slug>/.git`): pristine `upstream` history + a local working branch |
| `app_apply.py` | Explicitly validates, commits, compiles, and publishes one coherent mini-app source revision |
| `storage_io.py` | Filesystem helpers for per-app + shared storage; lives apart from `routes/storage.py` so `install.py` can reuse it. Also owns `etag_matches()`, the If-Match CAS compare — RFC 9110-correct (wildcard, weak tags, multi-value) plus deliberate tolerance for a proxy content-encoding suffix (Caddy `encode` rewrites `"<tok>"` to `"<tok>-gzip"`; a strict compare would 412 every compressible CAS write) |
| `storage_response.py` | Mutable-file responses pin an opened inode through streaming, so content, length and version headers stay consistent across atomic replacements. Linux descriptor aliases retain Starlette's bounded reads and byte-range support; offloaded path-send is disabled so descriptor lifetime stays with the response. |
| `streaming.py` | `ClosingStreamingResponse`: closes a server-sent event generator as soon as ASGI abandons a send, so a dropped reader's resources go promptly (system notify and update-batch progress streams) |
| `fs_locks.py` | In-process async locks serializing storage-tree / source-tree mutations against app uninstall |
| `app_compile_contract.py` | Canonical self-contained mini-app compiler contract, dependency list, and runtime ABI |
| `app_runtime_inject.js` | React + `mobius-runtime` bridge injected into every compiled app bundle |
| `agent_roles.py` | App agent access (`agent` in the manifest: `scope`, `allow_tools`, `reason`, and for Admin the owner `connections` its chats may use): Tools, Read and Edit agents run whole in a kernel-locked room (`scripts/mobius_fence.py`: Landlock walls plus a seccomp connect guard) with a run-bound agent key whose default-deny allow-list (`AgentKeyScope`) admits only the gateway, the app's own storage by scope, and the routes of declared tools; Admin and undeclared apps keep full access |
| `agent_gateway.py` | The Agent Gateway (`/api/agent-gateway`): a confined agent's only way to its model; serves only the run provider's model endpoints, drops provider-run tools the app did not declare, and adds the owner's login outside the room |
| `app_services.py` | Bounded JSON request/response execution for reviewed app-owned server policy; binds every invocation to the accepted immutable runtime and a short-lived app token |
| `commit_watch.py` | Calls back after a committed session write touches watched tables; drives `access_signal` and `public_service_index` without polling |
| `public_service_index.py` | In-process snapshot of which ids name a public app service, with each one's rate bucket and allowance, so the anonymous door counts and refuses callers without a query per request; committed app or alias changes discard it |
| `runtime_types.py` | Shared runtime type definitions |
| `net_utils.py` | SSRF-safe URL validation shared by the install fetcher and the proxy |
| `resource_access.py` | Resource-access helpers, incl. `live_app` / `live_app_or_404` (tombstone-aware app resolution) |
| `path_utils.py` | Path-safety helpers |

### Memory, skills, activity, scheduling

| File | Role |
|------|------|
| `memory.py` | `build_memory_block()` — assembles only recent-chat Summaries; graph/app data is never injected here |
| `skills.py` | Skill enumeration (flat `<name>.md` + external-convention `<name>/SKILL.md` dirs), dependency-free frontmatter parsing, provenance labels (`seed`/`agent`/`app:<slug>`/`installed:<source>`), and `write_index()` — the generated `shared/skills/skills-index.md` both providers Read (regenerated on boot, app-skill sync, and skill install/uninstall) |
| `activity.py` | Append-only JSONL platform-activity log (app_open, app_install, storage_write, …) |
| `self_reminders.py` | Agent self-scheduling: append-only store of relational check-ins |
| `theme.py` | Theme CSS management and HTML injection |
| `push.py` | VAPID key management and Web Push delivery |
| `push_relay.py` | Native push to the mobile app via the mobius.you relay (through the identity broker) |

### Identity app Railway read extensions

Installed Identity apps may use additive read opt-ins; without them the existing
response shapes remain unchanged for independently deployed strict clients.
`GET /api/identity/railway?dashboard=1` adds `dashboard_url` in available,
signed-out, reconnect, and unavailable states. It is the validated configured
account origin (the SSO issuer on managed installations) plus `/dashboard`, not
an upstream or request-supplied destination. Reading it never probes a protected
mutation. Deployment creation, deletion, resizing, recovery and Railway
disconnection remain account-dashboard actions, behind the owner's sign-in.

`GET /api/identity/railway/deployments/<id>/metrics?cost=1` forwards `cost=1`
through both the managed broker and linked-account bridge. Its optional `cost`
contains only display strings: `heading` (at most 200 characters), `note` (360),
and `percent` (40). The bridge validates those fields and projects away any
other cost fields; it never exposes raw billing data. Runtime, CPU, memory,
volume and network keep their existing exact contracts. An older account
service may omit cost even when requested; absence is unknown, not zero. The
managed broker admits only the canonical GET metrics query `cost=1` and rejects
other, duplicate or noncanonical query forms (route epoch 11).

### Recovery boundary

Managed recovery lives entirely outside this repository and process. The
launcher creates a short-lived worker on demand and relays a fixed-session
command through Railway's native SSH endpoint to the exact running service
instance. Möbius is not restarted, redeployed, reconfigured, or asked to run a
recovery listener. The worker is deleted when the session finishes or expires.

Self-hosters use the authority they already own:
`docker compose exec -u 0 app bash`. This attaches to the live container and
does not replace its normal process.

### Health, readiness, and database-degraded boot

`GET /api/health` is reachability and remains HTTP 200 whenever the process can
answer; the shell uses that distinction so a server fault never masquerades as
the device being offline. `GET /api/ready` is serviceability: it requires a
successfully initialized database with every mapped table and column, the
single-writer persistence actor, and the small set of boot-critical
chat/restart supervisors. Deployment and container probes use readiness.
`GET /api/health/strict` retains the database-only diagnostic contract.

The shell's `connectivityStore.js` owns reachability, service readiness, and
restart observation together. A response proves reachability even when the
service is not ready; delivery requires readiness and no unresolved restart.
`/api/ready` and `server_restarting` carry the worker's boot identity so an old
worker cannot acknowledge its own replacement. One response proves both
readiness and identity; there is no secondary health probe or timer fallback.

Boot first refuses a database older than the upgrade floor (`data_floor.py`):
the server then stays in degraded mode `data_floor_not_met`, with a message for
the owner as `detail`, having written nothing to the database and started
nothing else. The shell explains it from the reason in its setup check or
`/api/version`. A database it cannot check is refused the same way, as
`database_not_checked`.
Otherwise boot runs `create_all`, append-only migrations, and
`mapped_schema_gaps()` before starting any database owner. A
migration/initialization failure or remaining mapped-shape gap enters one
bounded degraded mode: ordinary APIs return a
deterministic 503, database startup tasks and supervisors do not run, cron
remains disabled, and static shell plus health, version, browser-bootstrap, and
the normally authenticated restart surface remain. External Recovery may alter
the database, but the process intentionally keeps its boot verdict until
restart; promoting only part of the skipped startup plan inside a health probe
would create a second, race-prone boot mechanism.

### Misc shared helpers

Agent-editable general-purpose modules — several sit on live chat paths and are
not part of the baked boot infrastructure.

| File | Role |
|------|------|
| `bootstrap.py` | First-boot bootstrap (`ensure_bootstrap_apps_installed`) for the platform's recovery and management apps; called idempotently from the FastAPI lifespan |
| `chat_log_redaction.py` | Server-side structural redaction for the gated chat-log read API |
| `http_caching.py` | Range/206 hardening for revalidating `FileResponse`s |
| `settled.py` | Thread work a cancelled caller must wait out. Under a lock, each thread call uses `run_settled`, so a cancel lands at the next call and never starts a new step, such as a public GitHub write. A whole section is settled only where an in-process rollback must run (App Apply, the tombstone purge). A plain `asyncio.to_thread` is allowed only for a read, marked `# unsettled: read-only (<reason>)`. `test_settled.py` lints direct calls in lock blocks; the markers are reviewed claims |
| `timeutil.py` | `now_naive_utc()` + `SOFT_DELETE_TTL`; SQLite stores naive datetimes (mixing aware/naive `TypeError`s on compare) |
| `presence.py` | Chat-broadcast presence (`has_watchers(chat_id)`) — `push.notify_owner` uses it to skip a push when a live SSE subscriber is already watching |
| `questions.py` | The AskUserQuestion pending-future registry + lifecycle (`_pending` dict; `register`/`get`/`claim_if`/`cancel`) — both SDK runners insert into it, `POST /messages` resolves, Stop cancels |

### Routes (`backend/app/routes/`)

Each module exposes a `router`; registration is in `routes/__init__.py`.

| File | Role |
|------|------|
| `auth.py` | Setup, login, CLI provider auth (`/api/auth/provider/*`) — Claude via self-managed PKCE OAuth, Codex via a `codex login --device-auth` subprocess |
| `apps.py` | Mini-app registry CRUD, `/module` and `/frame` serving (ETag revalidation), `POST /{id}/publish` (site snapshot → `/sites/<token>/`), and `DELETE /{id}/data` — wipe an app's runtime storage keeping it installed (no tombstone/recovery window; takes only the innermost `app_storage_lock`, liveness re-checked under it) |
| `app_update_batches.py` | `POST/GET /api/apps/update-batches`, `GET /{id}` and its `/{id}/events` SSE progress stream (owner or a `manage_apps` app; admission needs non-delegated control) |
| `chat.py` | `POST /api/chat/stop` — interrupts the agent turn |
| `chats.py` | Chat CRUD + reversible soft-delete with recovery; the chat-load serializer drops tool outputs >4KB to an `output_truncated`/`output_full_len` marker (read-side only — the stored message keeps the full text; blocks ≤4KB or without a message `ts` stay inline), lazy-fetched by `ToolBlock` on expand via `GET /{id}/tool-output?ts=&i=`; also `GET /{id}/agent-context` — read-only inspection of the assembled prompt (system prompt + injected memory / app-context / compaction blocks) |
| `chats_stream.py` | `POST /messages` (starts a turn, returns 202) + `GET /stream` (SSE) |
| `chat_logs.py` | Gated, redacted chat-log read API for mini-apps |
| `storage.py` | Per-app and shared file storage, plus confined immutable blob reads from full commits reachable on a shared repository's `main` branch (`GET /api/storage/shared-git/{repo}?revision=&file=`). The Git route applies the same Memory capability gate, rejects traversal/symlinks/submodules, and never reads the mutable worktree. |
| `app_services.py` | Authenticated same-app/owner and explicitly public adapters for reviewed app services; apps own their paths and domain behavior behind the bounded JSON process contract |
| `secrets.py` | Bounded encrypted secret storage scoped to an app; an app can write/delete/check its own values, while only the owner or owner-scoped agent can decrypt them; no cross-app access or listing surface |
| `fs.py` | Owner-facing filesystem + git oversight API |
| `uploads.py` | Per-chat file upload management |
| `media.py` | Owner-authenticated per-chat image serving from the canonical `/media/` path |
| `proxy.py` | Server-side CORS-bypass proxy for mini-apps |
| `local_services.py` | Guarded loopback proxy plus the shared gateway-origin adapter for owner-trusted backend web apps. Each service requires explicit `upstream_auth` and gateway opt-in; Möbius authority headers are stripped, cookies and redirects stay confined to `/services/<slug>`, the gateway hostname is reserved to enabled prefixes, frame blockers are relaxed only there, and invalid configuration fails closed |
| `standalone.py` | Trusted install/manifest host for mini-app PWAs. It injects inert app identity into the signed frontend, which renders the same `AppCanvas` opaque-frame boundary used by the workspace; app-authored code never executes in the top-level owner origin |
| `published.py` | Serves published site snapshots at `/sites/<token>/` — token-validated, traversal-confined static files from `/data/published/<token>/` (created by `POST /api/apps/{id}/publish` in `apps.py`; token stable per project) |
| `platform.py` | Owner-gated platform self-update: `GET /api/platform/status`, `POST /apply`, `POST /restart` (drives Settings → Updates; thin caller of `platform_update.py`) |
| `notify.py` | System-event notifications to active broadcasts |
| `notifications.py` | Push notification sending + history |
| `push.py` | Web Push subscriptions and native push devices |
| `theme.py` | `GET /api/theme` — effective theme CSS + bg with default fallback, plus the light/dark switch preview; `POST /api/theme/mode` — the switch |
| `settings.py` | Owner-level configuration |
| `github.py` | GitHub connect status + read-only REST/GraphQL passthrough for in-product upstream contributions (pairs with `github_auth.py` + the `contributing.md` skill) |
| `self_reminders.py` | Agent self-scheduling endpoints |
| `skills.py` | `GET /api/skills` (installed skills + provenance + 30-day usage), `POST /install` (fetch a `SKILL.md` dir or single markdown from GitHub via the same SSRF-safe fetcher as app installs; `.installed-skills.json` provenance sidecar; basename collision ⇒ 409), `DELETE /{name}` (installed-provenance only, git-snapshot before removal). Install/uninstall gated owner-or-`manage_skills` (the Skills app's permission, pattern of `manage_apps`) |
| `admin.py` | Admin / introspection endpoints (service-token gated) |
| `debug.py` | Observability: active SDK clients/sessions, broadcasts, chat logs, and resource facts/pressure |
| `client_error.py` | `POST /api/client-error` — record an uncaught client/app JS error |
Note: there is no `routes/ai.py` and no `POST /api/ai`. An older mini-app AI proxy lived there and was removed; mini-apps reach the agent via `window.mobius.chat`, `POST /api/apps/{id}/run-job`, or cron — not a synchronous AI endpoint.

## Resource facts and pressure

`resource_pressure.py` keeps observation separate from interpretation. Facts are
an on-demand snapshot of `/data` capacity and cgroup memory; pressure classifies
that snapshot as `normal`, `constrained`, `critical`, or `unknown`. The snapshot
is exposed through authenticated debug status but is not polled or stored.
Workload policy and owner communication remain separate future consumers.

## App execution tiers

Host-mediated device/browser access uses the versioned capability broker; see
[`CAPABILITIES.md`](CAPABILITIES.md) for the manifest, app API, wire protocol,
provider contract, lifecycle rules, and trust-tier escape hatches.
Server-side app jobs are owner-installed, reviewed scripts. The shared runner
gives each launch a short-lived app token, verifies that the job still belongs
to the live app, and keeps a revocable process-group lease. The script itself
runs with the Möbius process's filesystem authority, matching the platform's
single-owner trust model. App-token permissions still constrain API calls; they
are not presented as a process sandbox.

| Tier | Boundary and capability | UX / standalone consequence |
|---|---|---|
| Ordinary mini-app | `AppCanvas`-owned iframe without `allow-same-origin`; opaque origin, app-scoped JWT, memory-backed localStorage facade and `window.mobius.storage` | Safest default in both the workspace and `/apps/<slug>/`. The trusted standalone host owns manifest/offline identity while app-authored code stays behind the same opaque frame |
| Packaged nested document | `/app-embeds/by-id/<id>/…`; every response carries CSP `sandbox` without `allow-same-origin`, scoped `Access-Control-Allow-Origin: null`, and no frame denial | For a game/tool build nested below an ordinary wrapper. Relative subresources work online but an opaque child is not controlled by the shell SW, so only the entry document may be SW-cached; readiness must be a source-bound post-commit heartbeat, never iframe `load` or a null-origin prefetch probe |
| Owner-trusted full web service | Shared service-gateway origin distinct from the shell, shell-owned direct adapter, path-scoped host-only cookies and exact shell+gateway ancestor policy; never nested below the opaque wrapper | Lowest-friction path for existing full web apps. The gateway isolates the trust group from Möbius, but services on it share an origin and can reach one another |
| Independent or mutually untrusted service/PWA | Dedicated distinct origin (prefer a same-site subdomain), host-only cookies and exact shell+service ancestor policy | Strong service-to-service isolation plus independent manifest/SW/storage identity; costs one managed origin per isolated service |

For an ordinary mini-app, `window.mobius.storage` is implemented by a narrow
RPC bridge to a runtime in the shell realm. The shell runtime owns IndexedDB,
the read-through cache, and the durable outbox that the opaque child cannot
open. Every request is attributed to an exact mounted `contentWindow`; the host
runtime is keyed by both app id and immutable installation nonce, and token
rotation cannot reuse an old ready or in-flight runtime. Subscriptions are host
desired state, so writes from a buffered sibling frame and refreshes observed by
that host runtime repaint every subscribed frame while detached documents are
removed synchronously.

Opacity simplifies permissions: no ambient owner JWT, shell storage bleed, DOM
reach or cross-app authority. It does **not** by itself improve installability,
offline outboxes, cookies, media APIs or other origin-bound capabilities.

The shared service gateway is intentionally a trust-group boundary, not a
virtual per-path origin. Paths do not partition localStorage, DOM authority or
same-origin fetch. Deployment configures one gateway hostname once (a generated
Railway domain or one self-hosted DNS record), while each service must still opt
in through `local-services.json`. The gateway host serves no shell, API,
recovery or non-enabled service paths.

**Standalone host.** `/apps/<slug>/` is a trusted installable outer shell, not
a second app runtime. It owns auth, manifest identity, offline navigation,
installation and error chrome, then renders the app through the same
`AppCanvas` → `app-frame.html` protocol as the workspace. The owner credential
stays in signed platform code; only the short-lived app-scoped token crosses
into the opaque frame. The route fails closed if the signed frontend seam is
missing and the service worker evicts the retired direct-execution cache. See
[`STANDALONE_HOST_DESIGN.md`](STANDALONE_HOST_DESIGN.md) for the complete
invariant and verification contract. Full backend services still use the
shared service gateway or a dedicated origin according to their trust needs;
they are not ordinary standalone mini-apps.

## Frontend (`frontend/src/`)

React + Vite. Entry is `main.jsx` → `App.jsx`. `App.jsx` checks setup status and renders one of `SetupWizard` (first boot), `LoginForm` (no token), or `Shell` (authenticated). `Shell` owns drawer state and system-event handling; navigation and theme are extracted to hooks (`useNavigation`, `useTheme`).

### Desktop density and coordinate spaces

Desktop web (the `min-width: 1024px` shell) is denser than phones: CSS lengths
read at 0.9 of their phone size, and px font sizes of 11px or more stop at
11px. That density is generated at build time, not applied as a document zoom.
`frontend/scripts/postcss-desktop-density.mjs` follows each CSS rule that sets
px or rem lengths with a desktop copy: the rule's declarations from the first
scaled one onwards, in order (so a later refinement such as `border-top: 0`
after `border:` still wins), with px scaled by 0.9 and rounded to whole pixels
(box sizes to even pixels so centred glyphs stay centred; hairlines never drop
below 1px) and rem kept rem-relative through CSS `round()`, so the reader's
browser font size still applies. Text and edges land on whole pixels and render
as crisply as other desktop apps, where the old `zoom: 0.9` painted fractional
sizes. Rules desktop never matches (max-width below 1024px) and keyframes are
left alone; touch-only rules are scaled too, so a landscape iPad matches the
old zoom. rem custom properties scale unrounded (Tailwind multiplies
`--spacing` before use, and `round()` would break them in older browsers).

The copies are gated on the `mobius-desktop-density` class on `<html>` through
a zero-specificity `:where()`, and only the shell sets that class, so login,
setup, embedded chats and standalone or shared pages keep native sizes, as
they did when the zoom lived in `Shell.css`. The factor, breakpoint and class
live in `frontend/src/lib/desktopDensity.js`; the few desktop sizes owned by
JavaScript use it too (sidebar widths in `useDesktopSidebar.js`, pane tiers and
minimum pane sizes in `paneModel.js`). Icon sizes given as JSX attributes are
not scaled.

Mini-app frames are not scaled: apps render at their own native size.
`frontend/src/lib/layoutSpace.js` still converts client and layout space when a
document zoom is present (browser or embedder zoom), so custom geometry code
keeps using it rather than assuming the two spaces match.

### Top-level components (`frontend/src/components/`)

| Component (dir) | Role |
|-----------------|------|
| `Shell/Shell.jsx` | Logo bar, drawer, content area, system events; owns the app-iframe LRU cache (`appCache`, cap 4) |
| `Drawer/Drawer.jsx` | Slide-in nav: current chat, new chat, collapsible history, apps; `InstallSheet.jsx` is the PWA install prompt |
| `ChatView/` | Chat surface (its own subtree — see below) |
| `AppCanvas/AppCanvas.jsx` | Sandboxed `<iframe>` host for a mini-app + the postMessage init handshake |
| `ChatEmbed/` | In-app embedded chat surface (agent chat inside a mini-app). Chats can be project-scoped: `window.mobius.chat({ projectId })` forwards `project_id` on the app-chat create (create-time only — `AppChatPatch` has no `project_id`, so the resume PATCH ignores it); `chat.py` then scopes the injected `<app_context>`/`APP_STORAGE_DIR` to the `projects/<id>/` subdir of the app's storage dir and sets `APP_PROJECT_ID`. App-authored empty-state guidance can be changed on the stable mount with `handle.setGuidance(text)`; the correlated embed protocol updates presentation without remounting or granting new authority. |
| `SettingsView/` | Theme, provider auth, owner config, and the update/restart surface: platform + shell update status/apply ("Restart to finish"), two-step confirmed server Restart, version display (sha · build date from `/api/version`) |
| `SetupWizard/` | First-boot: account + provider auth |
| `LoginForm/` | Subsequent logins |
| `ProviderAuth/` | Provider-auth UI: `ProviderAuth.jsx` (Claude OAuth), `CodexAuth.jsx` (Codex device-auth), `ProviderRow.jsx` (shared per-provider row) |
| `ProviderModelPicker/` | `CLAUDE_MODELS`/`CODEX_MODELS` constants shared with `ChatSettingsPanel` (the old radio-list picker was superseded by the composer popover and is no longer rendered) |
| `ErrorBoundary/` | Top-level React error boundary |
| `Walkthrough/` | First-run walkthrough |
| `ui/` | Shared primitive UI components |

### Chat subtree (`frontend/src/components/ChatView/`)

The chat is large and self-contained; its hooks live beside it, not in `src/hooks/`. The scroll/spacer/keyboard behavior here is load-bearing — see `ChatView.css` and the lock-in tests in the repo-root `tests/` (`spacer.spec.mjs`, `second-send-pin.spec.mjs`).

| File | Role |
|------|------|
| `ChatView.jsx` | Message history, streaming render, scroll/spacer management, `handleStop` |
| `ChatInputBar.jsx` | Composer input |
| `ComposerPopover.jsx` | The `+` popover: attach files, model/effort/provider picker (rendered by `ChatSettingsPanel.jsx`), and the agent-context inspector entry |
| `AgentContextInspector.jsx` | "What the agent knows" sheet — renders `GET /api/chats/{id}/agent-context`; opened from the `+` popover |
| `MsgContent.jsx` | Per-message rendering: markdown, tool blocks, attachments |
| `ToolBlock.jsx` | Collapsible tool-execution block with status |
| `AssistantReply.jsx` | Owns one logical reply across hidden committed steers: selects live/saved source rows, retains their keyed anchors and activity, renders their blocks through `MsgContent.jsx`, and places one lazy References disclosure after the reply |
| `QuestionCard.jsx` | AskUserQuestion UI (gates the turn) |
| `QueuedMessages.jsx` | Tray of messages queued while a turn streams |
| `SteerSending.jsx` | "Sending…" for a steered message until the agent's cut: a line under its transcript row, or a foot row while that line is out of view |
| `CompactionCard.jsx` | Compaction summary affordance |
| `Attachments.jsx` | File/image attachment previews |
| `ConnectionStatus.jsx` | SSE reconnection indicator |
| `streamReducers.js` | Stream-event reducers |
| `chatRuntimeState.js` | Pure queue/stream branch helpers (`canFastForwardQueue`, referenced by the steer contract below) |
| `streamPromotion.js` | Pure helpers sealing live stream items into the exact identity-owned durable assistant row on promote/steer (`promoteAssistantStream`, `streamItemsHaveRenderableContent`) — ChatView owns *when* promotion happens, this owns *how* |
| `streamSnapshotCache.js` | Versioned `sessionStorage` cache of the visible streaming items plus their assistant-message identity (the R4 leave-and-return restore, and the handover between a chat's Standard and Builder copies) |
| `msgText.js` | Strips `<agent_experience>` blocks + the hidden attachment manifest from message text |
| `useStreamConnection.js` | SSE connection, text buffering, typewriter drain, sleep/wake reconnect |
| `useScrollMode.js` | Scroll-mode state machine |
| `usePaginationLifecycle.js` | Commit-boundary fence for asynchronous older-history requests and delayed follow-up frames |
| `useVoiceInput.js` | Web Speech API with Android-Chrome workarounds |
| `useFileUpload.js` | File-upload state + API calls |
| `hooks/usePendingQueue.js` | Owns the pending-queue state + all its mutations (optimistic vs server-confirmed `serverTs` rows); its `pendingMessagesRef` is what doSend and the steer/fast-forward gate read |
| `hooks/useBridgePartial.js` | One-shot mount-time decision: REPLACE the kept partial of an in-flight turn on first promote vs APPEND a new assistant message (ts-keyed, not role-keyed) |
| `markdown/` | `BlockRenderer.jsx`, `blocks.jsx`, `InlineContent.jsx`, `ImageLightbox.jsx`, `highlight.js` (lazy highlight.js), `math.js` (KaTeX) |

### Hooks (`frontend/src/hooks/`)

| Hook | Role |
|------|------|
| `useNavigation.js` | Navigation stack, pushState/popstate, the Navigation API (back-stack contract in *Navigation back-stack + drawer model* below) |
| `useTheme.js` | Theme CSS fetch, `@import` extraction, CSS-variable injection |
| `useSystemEventStream.js` | System-event SSE consumed by `Shell` |
| `useOnlineStatus.js` | Connectivity verdict (page-side `/api/health` probe; feeds SW connectivity) |
| `useProviderAuthStatus.js` | Provider auth status polling |
| `usePushSubscription.js` | Web Push subscription after login |
| `useNativePush.js` | Registers native push in the Möbius mobile app on load |
| `queries.js` | TanStack Query setup + query definitions |

### App runtime, service worker, libs

| File | Role |
|------|------|
| `frontend/public/mobius-runtime.js` | The `window.mobius` runtime injected into mini-apps inside the shared opaque frame used by both workspace and standalone hosts. Offline outbox + read-through cache live here |
| `frontend/public/app-frame.html` | The opaque mini-app frame: error UI, parent module broker, runtime bootstrap, and postMessage isolation |
| `frontend/src/sw.js` | Service worker: precache + mini-app code and standalone cache strategies |
| `frontend/src/sw-cache-policy.js` | Authoritative cache-route policy (see *Service worker + offline* below) |
| `frontend/src/lib/` | Cross-cutting helpers: `appToken.js`, `chatEmbed.js`, `themeService.js`, `connectivityStore.js`, `navHistory.js`, `errorLog.js`, etc. |

**Mini-app modules are self-contained.** `app_compile_contract.py` points Rolldown at the pinned production dependencies in `frontend/package.json`, injects React plus `mobius-runtime`, and bundles every used static import into one ESM artifact. Production minification intentionally does not preserve JavaScript function/class names; apps must use explicit labels and stable keys instead of `Function.name`. The opaque frame asks its exact controlled parent to fetch and transfer that artifact, so a cold offline load performs no dependency subrequests. A compiler banner carries both a host ABI and an artifact revision: bump the revision to rebuild installed bundles for additive runtime changes, and bump the ABI only when old and new hosts are incompatible. Public `/vendor/` files remain only for true browser assets that code refers to by URL (currently the pdf.js worker, KaTeX CSS/fonts, and the D3/Pixi classic scripts); they are not a package resolver.

## Where do I make a change?

| Task | Start here |
|------|------------|
| New API route | New module in `backend/app/routes/` exposing `router` → register in `routes/__init__.py` (`_load(...)` line + `__all__`) → mount in `main.py` |
| New ORM table / column | `backend/app/models.py` plus a new numbered function at the append-only end of `backend/app/schema_migrations.py`; run the frozen v0.0.4 upgrade contract (`create_all` never alters an existing table) and `test_schema_baseline.py` |
| Change request/response shape | `backend/app/schemas.py` + the owning route |
| Add an auth dependency / change CSRF | `backend/app/deps.py` |
| Persist anything chat-domain | A domain command in `backend/app/chat_writer.py` — never write `Chat.messages`/`Chat.pending_messages` directly |
| Add an AI provider | New `BaseProvider` subclass + a row in `PROVIDERS` (`backend/app/providers.py`) plus the matching SDK runner |
| Change chat streaming UI | `ChatView/ChatView.jsx` + `ChatView/useStreamConnection.js` (+ `streamReducers.js`) |
| Change chat scroll/spacer/keyboard | `ChatView/ChatView.jsx` + `ChatView.css`; run the spacer/send-pin tests in repo-root `tests/` |
| Change drawer / back-stack nav | `frontend/src/hooks/useNavigation.js` + `Shell/Shell.jsx` (read *Navigation back-stack + drawer model* below first) |
| Change the mini-app iframe / cache | `AppCanvas/AppCanvas.jsx` + `Shell/Shell.jsx` (`appCache`); ETag and frame/module serving in `routes/app_runtime.py` |
| Add an app-runtime capability | `frontend/public/mobius-runtime.js` + `app_runtime_inject.js`; bump the compiler artifact revision for additive compiled-bridge changes, or the ABI only for host-incompatible changes |
| Add a supported app package | Pin it in `frontend/package.json`, add it to `BUNDLED_RUNTIME_LIBS`, and run the compiler/offline-frame contracts |
| Change offline / SW behavior | `frontend/src/sw.js` + `frontend/src/sw-cache-policy.js` (read *Service worker + offline* below first) |
| Change the in-product agent's instructions | `skill/core.md` (constitution) or `backend/scripts/seed-skills/*.md` (per-task skills) — see below |
| Add/install a skill | Ecosystem installs go through `POST /api/skills/install` (`routes/skills.py`; the Skills app + `finding-skills.md` seed drive it); platform skills live in `backend/scripts/seed-skills/` and advance at server start from their recorded `.seed-skills.json` baseline, while local changes stay in place for review; the index (`skills-index.md`) is generated — never hand-edit it |
| Change a bootstrap app (Store / Skills / Memory / Reflection / Integrations / Social) | Change its catalog repository (`mobius-os/app-<slug>`). `backend/app/bootstrap.py` installs the canonical manifest on first boot; afterward the app is an ordinary owner-editable app under `/data/apps/<slug>` |
| Theme CSS / tokens | `backend/app/theme.py` + `routes/theme.py` + `frontend/src/hooks/useTheme.js` |

## In-product agent context — three layers

The in-product agent is a first-class reader of this code, and its behavior has three layers. (1) **Base constitution** — the live platform checkout's `skill/core.md`; `chat._read_skill_text()` caches only this tracked platform text for the process lifetime, so edits and platform updates take effect after a server restart. `/app/skill/core.md` is only the image-baked degraded-boot fallback when the live checkout is unavailable. (2) **Installed-app contributions** — any app's manifest may declare one root-level `system_prompt` markdown file; install review is the consent. When a chat starts its first turn, live (`deleted_at IS NULL`) app fragments are composed in stable id order with its effective base constitution and stored as one content-addressed prompt snapshot. Each fragment is read from the app's applied revision (`source_commit`), not from the live fragment file in its worktree, so an unapplied or half-written edit changes no prompt. Every later turn, provider switch, and compaction uses those exact bytes. Install, update, explicit Apply, and uninstall affect chats started afterwards, while an existing chat keeps the prompt it began with. (3) **On-demand skills** — `/data/shared/skills/*.md`; platform skills reconcile against `.seed-skills.json` at server start, preserving local changes, while app-owned skills arrive through manifests and are deactivated/restored with their owner app. Independently of optional apps, every chat maintains its name, a short `## Summary`, and a sparse journal (`## Digest`) under `/data/shared/memory/chats/<id>/index.md`. New sessions receive only recent descriptions + Summaries. The working agent writes that note as chat-note blocks in its own reply text; there is no turn-end summarizer. Compaction and handovers read the transcript; the journal is guidance. The optional Memory app owns graph instructions, its skill, reader, seeds, builder, Git publisher, and retrieval telemetry; no router/fact note is injected. Uninstall changes future chat prompts and removes the skill/jobs while leaving existing prompt snapshots and core chat summaries intact.

Platform skill reconciliation is a server startup step, not part of the source
updater or the image. The served checkout applies its own
`backend/scripts/seed-skills/`, so installed skills follow the running source and
a template-only release needs a restart rather than a new container image. An
image built before this handoff still reconciles from its entrypoint with its
baked seeds; the server step stays off until that container is replaced, so the
two never run together.
`.seed-skills.json` records the last platform bytes applied per skill.
An unchanged live copy advances to the next seed. An edited copy stays
untouched and shows a review status in `GET /api/skills` and the generated
index; a deleted copy stays absent and is recorded as `missing_local` in the
sidecar. After comparing exact local and platform bytes, the owner can
keep the local text (`init_skills.py --resolve NAME.md --decision keep-local
--expected-sha256 DIGEST`), take the platform version after archiving the local
bytes (`--decision take-upstream` with the same digest pin), or have an agent incorporate changes
and keep the result locally. Contributing a local improvement upstream remains
a separate, expressly authorized Contribute action. Existing installations
without a sidecar are adopted only when the live bytes match a historical seed
blob reachable from the applied checkout's `HEAD`; if that evidence is absent,
startup preserves the live file and marks it for review.
The sole non-history exception is two exact, previously identified unsafe
owner-curated copies of `platform-maintenance.md` and `cron.md`: boot archives
their bytes before replacing them with the safe seed. An edited variation
remains untouched. This is a safety migration, not a general update registry.
Retired seeds move to `/data/shared/retired-skills/` before leaving discovery,
and are installed again if a later running source ships them (for example after
an older image or the baked fallback retired them).
App and Skills-owned basenames are excluded from platform reconciliation.

## Data layout (`/data/` volume)

```
/data/
├── db/ultimate.db          SQLite database
├── compiled/app-*-<sha256>.js  immutable Rolldown output selected by each App row
├── apps/<slug>/index.jsx   agent-editable JSX source (keyed by app slug)
├── apps/<slug>/...          per-app runtime data + per-app git repo
├── .vault/                 key vault: encrypted keys, grants, app requests (socket-only)
├── shared/                 cross-app shared files (theme.css, skills/, memory/)
├── shell/                  agent's editable shell copy (src/ + dist/)
├── cli-auth/claude/        CLI credentials
├── cron-logs/              output from scheduled task scripts
├── published/<token>/      published site snapshots (shareable /sites/<token>/ URLs)
└── service-token.txt       owner JWT used only by the platform job wrapper (chmod 600)
```

SQLite is the only supported persistence runtime: the floor check refuses any
other database before boot, and the baseline schema is SQLite DDL. Adding
another database therefore requires an explicit driver, end-to-end
migration/readiness coverage, and deployment documentation.

`/data` is itself a git repo owned by the `mobius` user, tracking `shared/memory/` and `shared/skills/` with a nightly safety-net commit, so a bad memory consolidation or skill overwrite is recoverable. Inspect it as that user (`docker exec -u mobius ... git -C /data ...`) — as root it dies with "dubious ownership," which reads misleadingly as an empty/non-repo tree.

## Boot, self-heal, and how each layer updates

**Layers + where they live:** core platform = `/data/platform`, a git repo whose
backend is served from `backend/` and frontend from `frontend/dist`; mini-apps
(`/data/apps/<slug>`, each a git repo); baked boot infrastructure in the image;
Runtime trees are gitignored (db, compiled, .vault, cli-auth).

**Updates** flow through git. `backend/app/platform_update.py` is clone-native:
`/data/platform` is a real `git clone` of the canonical repo, so an update
fetches `origin/main`, carries working edits, and then fast-forwards or
compares the final local and upstream trees once. A conflict stays in an
isolated candidate worktree while the last-served commit remains live; the
resolved answer is merged with the live source again before activation. An
`import app.main` probe rolls
back rather than serving a broken tree. (It reuses `app_git`'s isolated git env +
`commit_local` but drops
the pre-slice-B baked-floor `upstream`-record model; card refs below point at the
maintainers' local `.pm/` backlog, gitignored and absent from a fresh clone.) The
served bundle is `/data/platform/frontend/dist` if a complete build exists else
baked `/app/static` (the #1 deploy gotcha — the volume masks a new baked dist;
always byte-check the served hash). Mini-apps update through each app's git repo + the store; freshness
rides ETags (`/module` = `updated_at` µs; `/frame` = compound
`updated_at`+content-hash). The backend has the same served-vs-baked gotcha as
the shell: a new image's `sha` advances on every deploy even while
`/data/platform` keeps serving the previous deploy's Python. `GET /api/version`
(`backend/app/main.py`) therefore reports the image identity (`sha`, `shell_sha`)
plus the SERVED-platform identity — `serving_source` (from the `/tmp/serving-source`
stamp `entrypoint.sh` writes at boot), `platform_sha`, `platform_dirty`,
`baked_sha`, `served_frontend`, and `frontend_source` — and
`scripts/deploy-prod.sh`'s verify step asserts these match its sync decision
(it also hard-blocks deploying a checkout strictly BEHIND
`origin/main`).

**Bootstrap apps (Store, Skills, Memory, Reflection, Integrations, and Social)**
install from their canonical catalog manifests through
`backend/app/bootstrap.py` on first boot. New deployments no longer install
Möbius · You: the Möbius account and models live in Settings; the built-in
provider discovers its catalogue through the service, and an existing copy is
an ordinary app. These are recovery or management
surfaces; domain apps are installed explicitly rather than named in platform
boot policy. Each becomes an ordinary owner-editable app under
`/data/apps/<slug>` and follows the same update and divergence rules as any
other catalog app. The bootstrap path also migrates rows left by old images
whose source still points at the retired platform-core tree; no app snapshot is
baked into the platform image.

**Recovery and self-heal.** Recovery is outside both the editable platform and
the normal app process. Managed recovery attaches through Railway native SSH;
self-hosted recovery attaches with `docker compose exec -u 0 app bash`. Neither
path introduces an alternate Möbius boot mode. A broken persistent clone falls
back to the baked backend, so the live container remains reachable to inspect.

Normal platform boot serves `/data/platform/backend` directly after an import
probe and validation of its served identity broker. Startup may finish or undo
an update interrupted during its own filesystem transaction, but it never
fetches or selects a newer release. Fetching and reconciling local source happen
only through the reviewed updater. An invalid existing clone or broker selects
the complete baked platform without overwriting, quarantining, or reseeding the
broken tree. Owner-data disaster recovery is the separate
`backup-data.py` / `restore-data.py` flow and is not automatically armed by
installing Möbius.

## Chat scroll + steer contract

**Owner-authoritative contract — v1.32 (2026-12-29).** This section is the
canonical source of truth for how a chat scrolls and steers. When implementation,
comments, and this contract disagree, the implementation/comments are the bug:
fix behavior to match this contract. If a real case is unspecified or the desired
behavior changes, agree the new rule with the owner first, update this versioned
section explicitly, and add or change the matching regression test; never silently
rewrite the contract around the behavior that happened to ship.

The Chat Issue Reporter mini-app carries an owner-readable snapshot of these rules
and attaches their rule ids to new diagnostic chats. The Playwright lock-in specs
(`tests/send-rule`, `spacer`, `second-send-pin`, `steer-queued`, `stream-reconnect`,
`backend/tests/test_chats_stream_steer`) encode this:

- **R0 — Two modes; explicit auto-scroll entrances.** A chat is either in **auto-scroll**
  (`FOLLOW_BOTTOM`, following the physical scroll tail as the reply streams) or **hold**
  (`PIN_USER_MSG` or `ANCHOR_AT`, staying at a pinned prompt or frozen reading
  position). Auto-scroll engages only through (a) the gesture-gated reader path
  after the user manually reaches or explicitly swipes toward the physical bottom,
  (b) a composer press or edit that begins at that physical bottom **unless a
  sent prompt is pinned with reply room remaining**, or (c) the
  live-send pin handoff when the streaming reply has consumed its exact reserved
  room, or (d) restoration of the exact pre-submit `FOLLOW_BOTTOM` once both
  an accepted same-turn question answer and its first renderable post-answer
  activity have committed, with no newer reader scroll. Answer acceptance alone
  never enters follow or moves through blank tail room. Only
  a send may create `PIN_USER_MSG`. Reservation does not create
  a second kind of bottom: when `FOLLOW_BOTTOM` is active, it follows the physical
  tail including any remaining room. Real output first consumes that room without
  advancing the tail; after the room reaches zero, the same tail advances with the
  stream. A viewport/keyboard change, foreground return, mount, or chat restoration
  must never create follow intent; a resize may only complete an already-armed
  live-send handoff when its responsive reservation reaches zero.
  Open questions that arrive at the end of a reply while the view follows it, or
  still holds a sent message at the top, are not part of the tail it follows
  (v1.31). The reply's end keeps its place
  above the composer in every frame, the questions wait below it, and the
  question button (or the jump arrow, once their first prompt shows) goes to
  them. Following otherwise goes on: the keyboard lifts the reply's end, a send
  from there pins, and the next turn's output is followed. Reaching the physical
  bottom, or choosing any other place, makes the questions part of the tail
  again. A reader already at the questions, and a refused Submit, are unaffected.
  Questions already open step aside while a turn runs and come back below its
  reply when it ends, the same way (v1.31). The room they leave is held (R1), so the transcript never
  gets shorter under the reader and nothing above them moves. Only when the
  questions fill the view does it move, once, to the end of the conversation
  above them, or it would be left empty. With the owner in
  the middle of answering one, they stay for that whole turn, last in the chat:
  then the reply is the tail and they wait below it.
- **R1 — Stable latest-turn reservation.** Dynamic bottom spacer derives from the
  latest user row and the real tail geometry, independent of whether that row has
  already entered the viewport. It reserves exactly enough room for that row to
  reach the active scroll viewport's top and shrinks as reply, tool, image, or
  other content fills the deficit. When a mobile keyboard reduces the visible
  scroll box, now-hidden blank room is removed from the spacer first. In
  `FOLLOW_BOTTOM` this keeps the visible content fixed while room remains; after
  the spacer reaches zero, only the overflow that no longer fits moves upward.
  Growth wholly above the latest user row moves that row and the list together,
  so the formula and the reservation are unchanged; no layout pass may retire
  or restore room on its own, because any later pass recomputes the same
  formula and a one-off exception reappears as blank space at the tail.
  A `PIN_USER_MSG` has one reachability exception: while the box is narrowed by
  a same-width software keyboard, it reserves against the largest same-width
  scroll box already observed. Closing the keyboard therefore cannot clamp the
  sent row for one painted frame before ResizeObserver restores the larger
  deficit. A width/orientation change or committed pane resize establishes a new
  ceiling. FOLLOW and ordinary anchors continue to use the active box. The full range
  for the current visible viewport must exist before a downward gesture approaches
  the final turn: crossing the latest-user viewport boundary must never extend
  `scrollHeight` after momentum settles. The remaining room survives turn
  completion when the reply is short. Expanding content consumes it; collapsing
  the same content restores the exact deficit. Scroll mode does not own the
  reservation; `PIN_USER_MSG`, `ANCHOR_AT`, `FOLLOW_BOTTOM`, mount/return, and
  disclosure settlement all see the same tail range. Only the DOM's latest user row
  participates—an older user row never gets a separate reservation. Durable anchor
  validation still rejects locations wholly inside reserved blank space, so
  restoring a chat lands on real conversation content. Transient submission
  holds share the same spacer owner: question submission reserves the exact
  anchor deficit through viewport changes until visible response activity or
  newer reader intent releases it (R6). A queued send may retain the minimum
  active-viewport deficit needed to keep the reading position when its composer
  clears; a manual Resume pressed from a reader hold takes the same hold, so the
  shorter notice that replaces its recovery card cannot clamp the text. That deficit and the latest-user deficit combine by maximum, never
  addition; queued submission inherits neither question follow intent nor the
  keyboard ceiling. Content growth consumes the room and newer reader intent
  replaces the hold. Neither submission's temporary authority survives restore.
  An answer sent from the owner-requests block keeps its place the way a sent
  message keeps its pin (v1.31): Submit records where the first answered entry in
  view is on screen (one wholly above the view is brought to the top), and the
  reservation keeps that place reachable whichever mode is active, until a later
  owner message follows it. A waiting row leaving the foot and a short reply
  therefore leave room below instead of sliding the conversation down, and the
  reply consumes that room. A hold on an answered entry stays on it in the
  answers' record; it never moves with the questions still open. Open questions
  stepping aside for a turn hold the conversation's place by the same rule
  (v1.31): where the row being read is on screen stays reachable, so the turn's
  output fills the room they left, and a hold on one of them moves to that row.
  Neither room is restored after a reload.
  Text stays put when something below it goes away (v1.32, owner-chosen): the
  Thinking row, a checklist, a row above the composer, a collapsed part. Each
  time the view settles in `FOLLOW_BOTTOM` or `ANCHOR_AT`, the controller
  records where the text on screen is, answered questions included, and the
  reservation keeps that place reachable. What leaves below the text therefore
  leaves room, which new text fills before anything moves up; what leaves
  between two texts (a turn folding its steps) leaves none. The place is
  always the last settled one: the reader's own scroll replaces it, so the room
  ends unseen once they scroll away from it. A view that gets shorter loses
  this room first; one that grows or reflows drops the place, because its tail
  moves with it. It never holds what follows the text (that may come and go),
  except open questions while they are all there is on screen.
  Text that itself got shorter is held only while it still reaches the middle
  of the view, so the room never leaves the screen mostly blank. At a Submit
  the answered entry's place is held instead (v1.31). A pin does not need the
  place, and it is not saved. Nothing is held before the transcript is on
  screen: while a chat opens, a running reply can be laid out alone before the
  messages above it.
- **R2 — One send rule everywhere.** The first visible user message always pins to
  the viewport top. Every subsequent direct, queued, promoted, or steered message
  pins only when its submit-time DOM snapshot is at the one physical
  tail. A send from an untouched pin measures that tail at its same-width
  pre-keyboard height while the soft keyboard is up, whether it is direct,
  queued, or steered (v1.30): the keyboard covering part of the reply is not
  the reader leaving the tail. The original prompt must still be at the exact
  pin target, without newer reader movement. Queueing from that pin keeps this
  standing for the next send until the reader moves.
  Reserved reply spacer remains part of that distance: once the reader moves
  upward through it—even while the latest user message remains visible—the chat is
  in hold and the next send must leave the viewport untouched. Subtracting spacer
  from the send decision creates a false second bottom and is forbidden. Physical
  geometry is authoritative for the send snapshot while `ScrollMode` settlement may
  trail a gesture or layout by a frame. A real user scroll after submission
  invalidates an automatic delayed queue promotion (a tap without scrolling does
  not). Explicit fast-forward reuses that snapshot through tray reflow while its
  reader generation remains current; after a real scroll it captures current
  physical geometry instead. Another scroll during the request invalidates that
  snapshot. Missing delayed intent degrades to hold, never to an inferred pin.
- **R3 — Pin holds until the reservation is filled.** A legitimate live pin
  transitions to `PIN_USER_MSG`, not immediately to `FOLLOW_BOTTOM`; the response
  first grows below the prompt without moving it. Exactly when the streaming reply
  consumes the reservation (spacer reaches zero), the armed pin hands off once to
  `FOLLOW_BOTTOM`. If the reply settles while any reservation remains, that handoff
  is retired only after committed geometry is stable across consecutive layout
  frames, and the prompt stays pinned; a one-frame terminal check cannot disarm
  just before final buffered text fills the reservation. Later idle layout changes
  cannot create follow. A non-pinning send preserves the exact reading anchor.
  A settled `PIN_USER_MSG` survives the complete mobile-keyboard open/close
  cycle without an intermediate displaced paint. An armed live pin keeps the sent row fixed while the resized active
  reservation remains; if the smaller visible viewport reduces that exact
  reservation to zero, the ordinary filled-reservation handoff enters
  `FOLLOW_BOTTOM` so covered live output moves into view and continues following.
  A retired or saved pin restores only as an ordinary `ANCHOR_AT`; pin ownership
  is never reconstructed by layout, lifecycle restoration, or a reader gesture.
  Terminal promotion makes this decision against the committed settled DOM,
  before paint, so a final browser clamp cannot race the pin or its exact
  filled-reservation handoff.
- **R4 — Exact leave-and-return.** Leaving, backgrounding, and returning restore the
  same visible anchor, even if the chat had been auto-scrolling and content grew while
  it was inactive. Return never jumps to the new tail and does not restore
  auto-scroll; the user must manually reach the bottom again. If there is no saved
  location, or its target row is no longer available, return shows the latest real
  conversation content at the viewport bottom once as a settled anchor. It must not
  manufacture a top-of-chat location or engage live following. That automatic tail
  fallback is not a reader-chosen location and must not be persisted on pagehide or
  shell reload; only a deliberate scroll/send/pagination position earns restoration.
  Exactness is bounded by real content: if a viewport growth or content collapse
  makes the saved target unreachable, clamp it to the nearest real conversation
  position, then apply R1 only if that viewport shows the latest user row.
  The durable reading coordinate belongs to the logical chat, not to every
  retained DOM copy. When Standard and Builder retain separate physical
  `ChatView`s for the same chat, only the surface participating in the active
  handoff owns that coordinate. Its visible-to-hidden edge freezes once and
  relinquishes persistence authority; an initially hidden owner writes nothing.
  The incoming owner re-enters through `INITIAL` and consumes the shared saved
  coordinate before it can paint. Hidden owners register no page-lifecycle
  persistence and cannot overwrite the active owner during reload. A settled
  `ANCHOR_AT` transfers by its existing semantic address rather than being
  re-measured after workspace geometry changes; only live follow/pin state is
  frozen from physical geometry. Retained Builder owners keep their projected
  pane rectangle while Standard paints, so even that required live-state freeze
  reads the geometry the outgoing owner actually displayed.
- **R5 — Reader owns gestures and layout-only sends.** From the first wheel/touch/key
  input until its scroll event lands, no layout path may write `scrollTop`: stream
  resize, spacer handoff, terminal promotion, catch-up, and viewport/keyboard resize
  all share the same ownership gate. Only an actual gesture-driven scroll invalidates
  delayed send intent. Send is a newer explicit action than the gesture that
  positioned it: after submit snapshots the synchronous geometry, a delayed browser
  `scroll` event from that pre-send gesture cannot cancel the new pin. Any input begun
  after submit opens fresh reader ownership and still wins. Queueing behind a live
  turn adds no transcript row, so it
  freezes the visible message before the queue tray/composer/keyboard reflow; the
  separately captured submit snapshot still controls the row when it is promoted
  or explicitly fast-forwarded, unless a newer real reader scroll replaced it.
  Never replace the input-to-first-scroll handoff with a fixed short window: under
  rendering load the browser may deliver that scroll later. Ownership begins only for
  inputs whose default action can scroll the transcript; ordinary typing, Enter, and
  control activation are not reader scroll intent. Editing controls retain their own
  navigation keys. A nested vertical surface marked `data-chat-scroll-region` retains
  wheel and touch input while it can scroll in that direction; only a gesture at its
  matching edge may chain to the transcript. Pointer/touch release handles taps,
  while scrolling-key input that produces no scroll releases on the next frame. Wheel
  input gets that early release only when its direction is exactly clamped at the
  matching scroll edge. An end-directed wheel or scroll-key input already clamped at
  the physical tail claims `FOLLOW_BOTTOM` before that no-scroll release; otherwise
  the browser's missing `scroll` event would discard explicit follow intent. An
  elapsed frame is not evidence that an in-range wheel was a
  no-op: renderer/compositor load can update geometry before the main-thread `scroll`
  handler runs. A meaningful touch swipe toward the end may enter `FOLLOW_BOTTOM`
  once even when the browser is already clamped at the physical tail and therefore
  emits no scroll event; coordinate comparison is the per-move hot path and physical
  geometry is read at most once for that gesture. After a real scroll lands,
  reader ownership remains active through a short trailing-edge quiet window.
  Physical touch contact is itself reader ownership (v1.23): from a touch
  pointer's first contact with the transcript until the last touch pointer
  lifts or cancels, the gesture cannot settle, the no-scroll dead-man cannot
  release, and no layout path may commit a direct or indirect scroll write — a
  finger resting on the glass mid-gesture holds the exact position it is
  touching, matching native `scrollend` semantics, which never fire during
  contact. The trailing quiet window is therefore measured from the later of
  the last owned scroll event and the last lift, so one contact episode (drag,
  pause, drag, lift, momentum) settles exactly once, with its full gesture
  history. A controller reinstall while contact is active (a transcript row
  committing mid-stream) preserves the live gesture rather than settling it.
  Contact evidence clears only on lift/cancel — including window-level
  delivery when the original element is replaced mid-gesture — page hide, or
  chat change; never on a timer, because an indefinitely resting finger is a
  legitimate reading hold. The
  hot scroll handler records intent and physical-tail arrival only; final anchor
  discovery, spacer sizing, mode transition, and persistence run once when momentum
  settles. Exact physical-tail intent belongs to
  the scroll event's geometry: reply growth during the quiet window cannot erase that
  the reader reached bottom. Deferred layout work may resume only after that final
  semantic location is committed, so a stale follow/pin cannot write in the handoff
  frame. A newer semantic action supersedes the pending settlement: Send and
  attention navigation discard the older decision after snapshotting current
  geometry, while a disclosure first settles any preceding gesture and then owns
  layout caused by its own expansion/collapse. A bounded dead-man remains the final
  escape hatch for any interrupted no-scroll gesture that holds no live touch
  contact.
  The first actual scroll event owned by each gesture also advances one monotonic
  reader-intent generation. Every direct scroll write and every indirect geometry
  write that can clamp scrolling (dynamic spacer height and composer clearance)
  must commit through the scroll controller only when both its captured generation
  is still current and the gesture gate is open. Deferred layout captured before a
  newer gesture is rejected; once that gesture settles, the controller adopts the
  current semantic location and performs one fresh geometry reconciliation. Waiting
  for the timing gate to expire never gives stale work its authority back.
  Historical pagination is the narrow exception for a non-semantic viewport
  compensation: after an older page arrives it captures the reader's latest
  nested content anchor, prepends and commits the rows synchronously, then moves
  `scrollTop` by exactly the inserted geometry before the same frame can paint.
  That compensation may run while touch or momentum still owns the viewport
  because it preserves rather than changes the content under the reader; it is
  rejected if any newer reader-intent generation landed after capture. Network
  time never owns an anchor or suppresses genuine reader movement. The captured
  compensation transaction survives the prepend's immediate React effect
  reinstall, rebases the live momentum direction into the translated coordinate
  space, and ignores only scroll events at its exact same-frame target. A
  stronger semantic mode chosen after the request began (such as Jump to
  latest, Send, or question submission) remains authoritative even when no
  physical scroll advanced the reader generation, but only until a later
  physical generation takes ownership. Each adopted mode records the reader
  generation at which it became current so mixed semantic/physical order is
  explicit rather than inferred from mode identity alone. An activation's
  asynchronous page responses are retired by layout-effect cleanup inside the
  commit that replaces its chat/search/load identity; passive cleanup is too
  late because a resolved response microtask could otherwise publish old-chat
  rows after the new transcript commits.
  User-driven history prefetch begins several visible
  viewports before the loaded boundary and may continue bounded pages while that
  headroom remains depleted; programmatic top landings still fetch nothing.
  An end-directed input already clamped at the tail may enter `FOLLOW_BOTTOM`
  without advancing that generation: no scroll occurred, so a delayed queued send
  retains the submit-time pin decision that the generation protects.
  A marked Q&A custom-answer field is the deliberate exception to "ordinary
  typing cannot scroll": changing its value can grow the field and cause the
  browser to move the transcript to keep the native caret visible. Only an
  ordinary `ANCHOR_AT` reading hold may adopt that native caret reveal. While
  the field is focused it joins the chat's existing `ResizeObserver`, so a
  keyboard viewport change and field growth resolve in one layout transaction.
  The usable bottom is the overlaid composer's top, not the scroll box's hidden
  physical bottom: multiline growth moves the field upward until the complete
  writing surface is visible there, then records that position as the new hold.
  Ordinary characters read only `scrollTop`; geometry is consulted only after
  the browser actually moves or the field resizes. The same reveal operation
  owns keyboard resize, native first-letter caret movement, and multiline
  growth, so none can replay a position chosen by another. Stronger location
  contracts keep layout ownership:
  `FOLLOW_BOTTOM` absorbs the new line in its normal ResizeObserver pass, while
  pins, reserved-tail holds, and the question-submission overlay remain fixed.
- **R5a — Attention nudges reveal the usable tail.** Tapping an offscreen question
  or paused-turn nudge is an explicit one-shot reading action: it lands at the
  physical tail, including the list's composer-clearance padding, so the card's
  Submit or Resume control is visible above the overlaid composer. It becomes a
  settled `ANCHOR_AT` hold rather than `FOLLOW_BOTTOM`; revealing an attention
  control must not manufacture future live-follow intent. Both actions route
  through the scroll controller instead of calling `scrollIntoView`, because
  viewport intersection alone cannot detect that the absolutely-positioned
  composer is covering the target. The floating jump-to-latest control
  (owner ask, 2026-08-04) is the same explicit one-shot action through the
  controller's physical-tail reveal and explicitly resumes `FOLLOW_BOTTOM` so
  subsequent output remains visible.
  Its visibility is a pure physical-tail geometry read outside the controller's
  ownership gates: it renders only while the reader holds a position away from
  the physical tail, including after an upward move through reserved room. A fresh
  live-send reservation does not summon it while `PIN_USER_MSG` owns that expected
  latest-turn location, including during R1's transient keyboard-close ceiling. Nor
  does the empty room held for open questions that stepped aside. It yields
  to a visible attention nudge, which navigates to the same tail with strictly
  more context.
- **R5b — One keyboard geometry signal; reservation-responsive resize.** Shell alone
  reconciles a browser's visual viewport into the visible shell frame. The chat
  does not race Shell with a second direct visual-viewport listener: its own
  scroll-box `ResizeObserver` is the sole downstream signal that keyboard layout
  has actually landed. A resize recalculates the latest-turn spacer from the
  active scroll-box height, then reapplies the mode that already owns the chat.
  PIN alone pre-reserves the largest already-observed same-width height, because
  native viewport growth can clamp `scrollTop` one paint before ResizeObserver's
  callback; this is reachability geometry, not a second viewport listener.
  `PIN_USER_MSG` keeps the sent row at its pinned offset while reservation remains,
  `ANCHOR_AT` keeps the same row offset, and `FOLLOW_BOTTOM` follows the resized
  physical tail without moving through blank room. The only ordinary mode change
  is R3's existing armed-pin handoff when the responsive spacer reaches zero; a
  settled pin never gains follow from resize geometry. The R6 question-submission
  release and focused native-caret rebase remain the two explicit editing rules,
  not a general keyboard heuristic. Open/close cycles therefore repeat the same
  idempotent operation every time. Browser clamps and controller writes may emit
  `scroll` while the box is changing, but only a gesture-owned scroll may change
  the reader's semantic mode.
- **R6 — One lossless active assistant row.** Live stream items, a persisted partial,
  and the settled transcript are alternate sources for one active assistant row, not
  separate answers. The answer response declares this ownership independently as
  `answer_turn: "same" | "new"`: an in-process question answer (`answer_delivered`)
  resumes that same row and turn, so answering must not retire its source bridge.
  Submitting an in-message answer is also a deliberate reading action. Pointer
  activation commits the exact question-card address and its already-observed
  full-height reservation before native focus can close the keyboard; the click
  then confirms that same card—not merely its potentially enormous assistant
  row—as a transient `ANCHOR_AT` together with the exact scroll write. The card
  also carries a stable semantic locator, while layout-transparent event wrappers
  remain in the structural fallback address, so active/durable source handoff or
  preceding-block reconciliation cannot silently retarget the hold. This
  prevents pending-card or earlier activity reflow from moving the question
  while the answer request is unresolved. When the same running turn accepts the answer,
  that overlay remains in place. It releases back to `FOLLOW_BOTTOM` only once
  the first renderable post-answer activity also commits, follow owned the
  unanswered card, and no newer reader scroll or semantic location superseded
  it. If response activity races the answer request, neither boundary moves the
  card alone: the release waits until both commits exist. A card that
  began in hold remains held, and a recovered `answer_turn: "new"` continuation
  never gains follow. The exact temporary hold is scoped to the viewport where
  Submit occurred. If the mobile keyboard changes the viewport first, the controller
  restores the mode that owned the unanswered card before sizing the new geometry.
  Acceptance therefore adds no movement; an already-followed tail begins moving
  only with the response it is following. The keyboard still moves the card exactly
  as it would have moved unanswered.
  The transient hold is stripped before persistence. A failed answer keeps that
  settled reading anchor for the retryable card rather than manufacturing follow
  intent again.
  While the custom-answer field is focused, a visual-viewport change may rebase
  an ordinary `ANCHOR_AT` hold to the browser's current caret-visible position
  instead of reapplying its stale pre-edit offset. `PIN_USER_MSG`,
  `HOLD_RESERVED_TAIL`, `FOLLOW_BOTTOM`, and the transient question-submission
  overlay retain their existing stronger rules. The editing lifecycle remains
  active through keyboard-closing focusout until the full pane height returns,
  preventing alternating browser/controller corrections without reserving any
  extra conversation tail space.
  The source handoff
  preserves the question, its answer, and every pre/post-answer thinking, tool, and
  text block in event order, without hiding, duplicating, or reordering them. Only a
  recovered answer whose POST returns `started` creates a new hidden continuation.
  Switching sources preserves the active row's anchor identity and writes no scroll.
  One durable assistant-message `id` follows every current segment from the run-start
  live stub through sink snapshots/control events, `live_assistant`, the settled
  transcript, SSE/session cache, active rendering, and terminal promotion. The same
  id updates exactly that row even when later same-turn control rows follow it; a new
  id appends at the tail. A steer seals one id and rotates to the next. Timestamp,
  role, and content inference are reserved for id-less rolling history and may never
  cross a later visible turn or a different explicit id.
- **R6a — Exact steer replay is one continuous answer.** A committed steer stamps
  every inserted owner row with durable `steered: true` provenance. That marker,
  not transcript adjacency or fuzzy content overlap, authorizes replay projection
  across the boundary. Explicit differing run identities always fail closed.
  When the first post-steer text block starts with the complete terminal sealed
  text section exactly, the repeated raw prefix remains stored but only its unseen
  suffix renders below a visible owner row. A platform-hidden steer within the
  same explicit run instead forms one presentation reply: across an empty seam,
  exact replay extends the original Markdown text surface without a false paragraph
  break. Thoughts, tools, cards, or positioned timeline activity at the seam prevent
  text fusion and keep their original chronological place. Each physical row,
  key, anchor, source block index and raw transcript remains addressable. Reply
  References render once at the final visible segment, combining per-message
  bounded metadata lazily, deduplicating URLs, and retaining successfully read
  pages when another fails. Real owner messages and different runs never share
  this footer. While the
  turn is active, a growing new text block that is itself still an exact prefix of
  the sealed text stays provisionally hidden; the first mismatch immediately
  reveals the complete accumulated block. A settled shorter response, an ordinary
  send, an ambiguous sealed text section, a tool/question/error before the continuation,
  or a cut inside an open Markdown/container construct all fail closed and render
  the post-steer response intact. A plain-text cut may split a word at any
  Unicode grapheme boundary, but never splits a character reference. Literal
  Markdown that later input could reinterpret also fails closed, so a
  cut decision cannot reverse while the continuation grows. Leading thinking
  remains visible, while thinking and tool blocks are
  never compared, trimmed, reordered, or hidden by this rule. The same projection
  consumes Claude and Codex's shared committed cut,
  survives refresh/reconnect without rewriting `Chat.messages`, and changes no
  message identity or scroll mode.
The transition table is intentionally exhaustive; adding a new send or lifecycle
path means routing it through the same entries rather than inventing another rule:

| Event | Before | After | Scroll write |
|---|---|---|---|
| First direct/queued/steered user row becomes visible | any | `PIN_USER_MSG` | New row to top |
| Later send submitted at the physical autoscroll tail (mode may be one frame stale; a follower still where `FOLLOW_BOTTOM` last wrote counts before layout follows newly committed output) | any | `PIN_USER_MSG` | New row to top |
| Later direct/queued/steered send with the soft keyboard up, from an untouched pin whose tail is within its pre-keyboard height | pin, or the hold a queued send took over it | `PIN_USER_MSG` | New row to top |
| Later send submitted anywhere else | hold or stale follow | `ANCHOR_AT`/existing hold | None |
| Reader reaches or explicitly swipes toward physical bottom | any | `FOLLOW_BOTTOM` | User-owned; follow the one physical tail, including remaining reservation |
| Composer press or edit while a sent prompt has reserved reply room | live or settled pin | same pin | Keep the prompt at the top even if the keyboard covers some of the reply; an explicit scroll to the tail still follows |
| Composer press or edit begins at physical bottom | other hold | `FOLLOW_BOTTOM` | No immediate write; the next owned layout follows the existing physical tail |
| Current assistant disclosure expands at the physical tail | `FOLLOW_BOTTOM` | same follow | Defer layout through the press, then follow the expanded live tail |
| Any other disclosure expands | any | `ANCHOR_AT` | From follow, freeze the tapped header; from an existing hold, preserve its visible anchor. The R1 reservation stays formula-owned. Collapse keeps the existing mode |
| Reader scrolls manually away from bottom | any | `ANCHOR_AT` | User-owned |
| Reply grows while an armed live pin still has reserved room | pin hold | same pin hold | Keep prompt fixed |
| Streaming reply consumes the armed pin reservation | pin hold | `FOLLOW_BOTTOM` | Follow physical tail |
| Short reply settles before consuming the reservation | armed pin hold | settled pin hold | Keep prompt fixed; retire automatic handoff |
| Other layout grows/collapses while latest user is visible | any hold | same hold | Consume/restore exact R1 deficit |
| Something below the text leaves or shrinks (Thinking row, checklist, a row above the composer) | follow or anchor hold | same mode | None: the text keeps its place and the room it leaves is reserved (R1) |
| Latest user leaves the viewport | any | same reader mode | Collapse spacer to zero |
| Viewport/keyboard changes | armed `PIN_USER_MSG` | same pin while responsive room remains; `FOLLOW_BOTTOM` if it reaches zero | Keep the same-width pin ceiling reachable before growth; reapply pin or perform R3's ordinary filled-reservation handoff |
| Viewport/keyboard changes | settled `PIN_USER_MSG` | same `PIN_USER_MSG` | Reapply the same pin; geometry never reclassifies it |
| Viewport/keyboard changes | follow or anchor hold | same mode | Resize reservation to the visible scroll box, then reapply the physical tail or exact anchor; never create or retire follow |
| Chat exits/backgrounds/returns | any | `ANCHOR_AT` | Restore exact saved anchor |
| In-message question Submit begins | any | transient card-addressed `ANCHOR_AT` over the prior mode | Hold the exact submitted question until response activity or newer reader intent |
| Owner-requests block Submit | any | tail readers `FOLLOW_BOTTOM` (at once at the physical bottom, else from the reply's first content); others keep their hold | None at Submit: the answered entry's place stays reachable (R1) and the reply consumes the room |
| Same running turn accepts a question answer | transient question anchor over any prior mode | same transient anchor; same active assistant row | None; acceptance alone does not move through blank tail room |
| First renderable activity after an accepted same-turn answer | transient question anchor over prior follow, with no newer reader scroll/location | prior `FOLLOW_BOTTOM`; same active assistant row | Resume the one physical live tail with the response commit |
| First renderable activity after an accepted same-turn answer | transient question anchor over hold, or superseded submit intent | existing hold | None; resumed output grows below the reader |
| Viewport/keyboard/pane changes after question submission | transient question anchor | same transient question anchor | Recompute reachability and reapply the exact anchor; responsive geometry never releases submission |
| Focused Q&A custom answer grows or its keyboard viewport changes | ordinary hold | current caret-visible `ANCHOR_AT` | Browser may reveal the caret once; controller rebases instead of snapping back. Pins, reserved-tail holds, follow, and submission overlay are unchanged |
| Live assistant row settles to the durable transcript | any | same mode and row identity | None (except R3's exact spacer handoff) |
| Offscreen question or paused-turn nudge tapped | any hold | `ANCHOR_AT` at physical tail | User-requested one-shot move; clears the overlaid composer |

Controller structure is part of the contract, not an implementation detail:

- `ChatView` may read `modeRef` for a submit snapshot but must not assign it.
  It emits send, queue, pagination, and lifecycle events through the semantic
  methods returned by `useScrollMode`.
- `ChatView` declares whether its physical surface owns the chat's durable
  reading coordinate. `useScrollMode` alone transfers that authority, persists
  the outgoing coordinate, and resets the incoming owner for restoration.
  Hidden retained owners may keep DOM geometry but are never persistence
  writers; do not reintroduce a second freeze call in `ChatView`.
- Every live mode mutation goes through `transitionMode`, whose entry guard permits
  new pins only from send and new follow only from a physical-bottom gesture or
  an already-armed pin's filled-reservation handoff. Every mode-owned `scrollTop`
  write goes through `writeMode`. The exported `applyMode` executor is for the
  controller and pure unit tests, not a second live writer.
- `useScrollMode` is the sole writer of `.spacer-dynamic` height and the
  composer-clearance CSS geometry. Those indirect writes and every `writeMode`
  call share R5's reader-generation commit gate. Spacer height is
  derived from the latest user row, active scroll-box height (plus R1's transient
  same-width pin ceiling), and exact tail deficit or transient submission reachability;
  disclosure helpers and renderers may preserve an on-screen anchor but may never
  prime, enlarge, or unwind spacer themselves.
- The gesture-gated `scroll` event reads physical-bottom geometry directly.
  Do not reintroduce a sentinel or asynchronous observer as a second bottom
  authority: its delayed state can contradict the viewport that caused the
  event.
- Shell owns the browser visual-viewport subscription. The chat observes only
  its resulting scroll-box size; do not add a second direct visual-viewport
  listener to the scroll controller or keyboard ordering becomes registration-
  dependent again.
- `window.__mobiusChatScrollTrace` keeps bounded, content-free transition and
  actual-write history for diagnosis. It records mode kinds, armed state, and
  geometry only—never message text, keys, or cids.

Thinking/reasoning deltas also carry a semantic `segment_id` end to end. Token
deltas with the same id concatenate verbatim; a new provider summary/content index
adds a paragraph boundary before live rendering and durable reduction. The renderer
repairs the legacy glued-bold seam (`****`) for already-saved chats, while legacy
events without ids retain raw token concatenation so mid-word fragments are never
split heuristically.

The live thinking timer is runner-time, not component lifetime. Each delta keeps
its server `ts`; `catch_up_done` carries the server clock at replay completion, and
the frontend re-anchors only a trailing live thinking block from those two server
values before committing the replay. Reconciliation may move that clock forward
but never backward. Do not derive a remounted timer solely from `Date.now()` or the
client arrival time of replayed deltas: catch-up arrives as a burst and that makes a
minutes-old turn visibly restart at one second.

Only the latest user row makes R1's reservation current. Reservation lifetime
follows the exact remaining tail deficit, not viewport visibility, turn completion,
or a particular scroll mode.
- **A restored send is one logical message.** The frontend scopes the draft
  identity to the chat and reuses its client-minted `cid` when an ambiguous
  failed POST restores an unchanged composer. The route checks that durable
  identity before queue or provider side effects; `StartTurn`,
  `AppendPending`, and steer persistence retain actor-level de-duplication as
  backstops. A cid already in the transcript is acknowledged without appending
  a row or waking the provider. A cid still pending keeps its existing queue
  position behind an active turn; an idle stale queue follows the normal
  single-run self-heal. If a later turn is active, retry reconciliation
  preserves that unrelated live stream.
- **Steer = separate rows, one turn.** Steered queued messages render as separate
  transcript rows in send order (`insertMessageBatchByTs`), never one stranded
  after the reply. Rows one cut commits together, including separate sends Claude
  picked up at the same step, share a `provider_batch` and display as one message.
  The agent receives them joined by `\n\n` (clean paragraphs,
  not a `\n` blob). The request binds to specific queued rows by their stable
  `cid` (`consume_pending_cids`; `_selected_force_steer_pending` selects by cid) —
  the earlier byte-for-byte content match existed only because no shared id
  crossed the wire, and is gone. The fast-forward button shows only when every
  queued row is server-confirmed (`canFastForwardQueue`; the `serverTs` flag).
  A steer landing before any renderable assistant output seals nothing — the
  empty/whitespace pre-steer segment is dropped symmetrically on the live path
  (`streamPromotion.streamItemsHaveRenderableContent`) and the persisted path
  (`events.blocks_have_renderable_content`, gating the seal in `chat.py`), so no
  stray empty assistant bubble precedes the steered row; a single real token still
  seals, correctly placed before it (card 166). Keep the two predicates aligned.
- **Regression guards (owner-observed prod bugs):** an at-bottom send must not land
  mid-viewport; a steered row must not render after the agent's reply.

### Automatic continuation after limits and planned restarts

Automatic continuation reuses one durable run transition with separate
chat-local policies and cause validation. Provider-limit exits mark their exact
`ChatRun` as `parked` until the parsed reset time. A planned restart creates a
fresh nonce and, **before provider interruption**, stamps it onto every exact
live run in one writer transaction. Provider stops then run concurrently; clean
stops finalize and become due-now parks immediately, while a slow stop or failed
terminal transcript write keeps its exact nonce-stamped `running` row for boot
recovery. The platform process then publishes an intent and restart request; it
does not terminate itself on the normal path.

The frozen root-owned entrypoint poller validates and consumes the request,
records its one-shot nonce in `/data/.restart-ledger`, and only then asks the
image's container supervisor (`backend/runtime/container_supervisor.py`) to end
the boot and rerun the entrypoint inside the same container. If the worker
cannot publish its request at all, it ends its boot as a failure (SIGKILL, exit
137), so the host's restart policy replaces the container. Because an in-app
Restart keeps the container, root-made changes outside `/data` (for example
under `/etc`, `/usr` or `/app`) survive it on every host, as they already did
under Docker's own restart; only a container replacement (a redeploy or image
update) resets them. At the very start of the next entrypoint invocation, the
ledger binds that accepted nonce to the new `MOBIUS_BOOT_ID`. The app only continues a
restart park when the root-owned boot acknowledgement matches the nonce on the
latest exact DB run and the restart policy is on. At startup, the same
authorization converts matching stranded `running` rows into due restart parks
after finalizing their persisted partial transcript; this happens before the
writer starts and before the initial continuation sweep. The supervisor attests
the boot transition; the database owns run identity. An intent merely written
before a crash/OOM, an acknowledgement skipped by a failed handshake, or an
acknowledgement left across another boot authorizes nothing. Transcript text is
presentation, never restart-cause evidence.

A stop the host asks for (a machine reboot, `docker restart`, a redeploy) uses
the same nonce, stamp and acknowledgement. On SIGTERM the platform stamps its
live runs and records an intent within the five seconds the container supervisor
gives a stopping boot. The supervisor, which received the stop signal itself, has the ledger
accept that intent after the boot ends, and a boot within ten minutes continues
the chats. A crash or OOM kill sends no stop signal, so its chats still wait for
a manual Resume, and so do the chats of a second host stop within ten minutes of
one that was continued: a host that keeps stopping Möbius must not keep
relaunching the work that may be causing it.

| Event | Durable result | Boot/sweep result |
|-------|----------------|-------------------|
| Provider usage/rate limit | exact run `parked` until reset | notify; continue if the usage policy is on |
| Accepted planned restart, exact park + boot nonce match | exact run `parked`, reason `restart`, nonce, due now | continue immediately if the restart policy is on; preserve app attribution unless newer owner input takes over |
| Accepted planned restart, stop/finalize did not settle | exact latest run remains `running` with the authenticated nonce | finalize partials, convert to due restart park, then continue in the same pre-yield pass |
| Crash/OOM before supervisor acknowledgement | unacknowledged park or generic `running` evidence | resolve/reconcile to manual resumable interruption |
| Repeated/unrelated boot before claim | acknowledgement is retired by boot-id mismatch | manual resumable interruption |
| Policy off, unanswered question, or app work queued after the parked run | due park resolves without an automatic send | notify/manual owner action |
| Owner sends, switches provider, deletes the chat, or a newer run wins | old park is superseded by the existing latest-run fence | no stale continuation |
| Restart task creation fails after promotion | exact promoted rows roll back; restart park becomes `interrupted` | manual recovery; one-shot cause is not retried |

Eligibility is rechecked under the per-chat transition lock immediately before
promotion. Provider-limit retries are staggered one at a time; an authenticated
planned restart restores the exact set that was already concurrent, so its
eligible chats launch in small batches. While each pass makes progress, the
supervisor promptly drains the durable remainder without waiting for launched
turns to finish; a no-progress pass falls back to the ordinary retry cadence.
An app-initiated restart continuation carries the same app id into the next
durable run unless a newer owner send is already queued and becomes the next
run's actor; provider-limit retries remain owner-only, and app work queued after
a park is never absorbed. Manual Resume and physical restart, usage-limit, and
resource recovery persist their product control in `ChatRun.continuation_json`,
not in `Chat.messages` or `Chat.pending_messages`. Providers receive a temporary
recovery prompt reconstructed from that exact control. A stable client control
id makes manual retries idempotent without inventing owner speech. Existing
transcript-backed recoveries remain readable for safe replay across upgrades;
generic coordinator continuations retain their exact supplied content and
replay contract.

The sweep is cheap: one indexed due-row query immediately at boot, on
`chat_run_finished`, and on a 60-second fallback. Startup captures the boot
authorization once and threads that exact value through reconciliation and
every supervisor sweep, so a later ledger read cannot disagree with the boot.
When a successful pass leaves a restart remainder, the same supervisor follows
up after two seconds; a no-progress pass returns to the event/60-second cadence.
It creates neither per-chat workers nor a permanent short poll. Paid
provider-limit continuation (`auto_resume_on_limit`) is an owner choice that
initially defaults off; each chat stores it independently, and changing it
seeds future chats without rewriting existing conversations. Planned-restart
continuation is always on and has no owner toggle — Möbius interrupted the work
itself, so it should just continue. The per-chat `auto_resume_on_restart`
column remains only as an internal latch: it defaults on and is cleared solely
by `delegations.mark_cancelled`, so a cancelled delegated child cannot
resurrect itself when the boot sweep claims restart parks.

### A Goal owns an outcome; attempts own execution

`ChatGoal` owns the original objective, revision-checked checklist, checkpoint,
next step, and explicit Completed / Cannot complete / Cancelled outcome.
`ChatRun.goal_id` attaches an execution attempt without replacing that obligation.
Task edits and terminal settlement share one transaction: a refusal saves neither.
A green checklist alone is not completion, and an interruption is not capitulation.

The writer records a deliberate Stop or quiet card answer as a Goal hold before
interrupting execution. `hold_json` identifies the actor, exact action/card and
attempt, and time. Generic `FinishRun` never manufactures Goal intent. Absent or
invalid historical attribution remains held but neutral: **Interrupted**, never
**Paused by you**. Dismissal and verified terminal outcomes remain distinct.
Migrations 0081/0082 add nullable provenance without rewriting historical intent.

Resume uses the existing acknowledged continuation path. A Goal action carries
its exact ID and revision; a reply action carries its physical run ID. Neither is
queued behind activation or allowed to bypass a saved question. Receipt retries
acknowledge only the original target. Named `update_goal` can attach later owner
work to a retained Goal, preserving its objective and checklist. Reopening a hold
requires durable owner-admission evidence, not a different run ID or guessed text.
`owner_input_at` records direct/queued acceptance; physical recovery inherits that
time rather than renewing authority. Unknown holds accept new owner input, not
inherited recovery. Automatic results and parks cannot override held/settled work.

An unfinished Goal retains responsibility until a truthful outcome, answerable
saved card, or genuine automatic wake. The existing writer/continuation runner
admits a bounded settlement follow-up after a clean unhanded ending. Each
follow-up records how many Goal tasks were complete when it began
(`continuation_json.goal_follow_up`), and resource, restart and capacity
retries carry that mark forward. Another follow-up is admitted only when the
Goal has more completed tasks than that mark; owner input, a manual Resume or
a new Wait, helper or dependency result starts without a mark. A follow-up that completes no task and ends unhanded
records a visible technical recovery failure, not a fabricated outcome. There
is no numeric cap: every further pass is bought by a completed task recorded
in a new plan revision, the count is a high-water mark (reopening a task does
not raise it, and plan edits never remove tasks), and Stop, holds, dismissal,
owner cards and resource admission still win before this seam. No separate
Goal worker, unlimited retry, or automatic crash/Stop recovery exists.
Settlement, claim-source checks and Goal labels read one answer,
`GoalHandoffs.next_step_owner`, built from typed records for that exact Goal's
cards, Waits, self-resuming helpers, claim dependencies and parks: running,
owner input, queued work, a Wait, a helper, a dependency or an automatic park
owns the next step; a manual park, or only a Wait result held for Resume, does
not, and the owner sees Resume. After a clean ending, `after_clean_end` gives exactly one of owned, a
follow-up, or the visible unfinished note. A viable pending claim follow or
owed automatic outcome owns the next step; a missing or failed source is
manual recovery, not a healthy handoff. The Goal presentation names the source chat and condition
without implying a polling deadline;
chat-wide handoff guards conflicting actions without borrowing another task's
question. Retired revision-budget columns remain inert historical schema.


Claim follows are `GoalDependency` rows, separate from observable/timed Waits.
A collision or approval de-duplication registers the exact open top-level Goal
against the claim's **acquisition UUID**, atomically with the ownership decision.
Transfers retain that UUID; release then reacquisition gets a new UUID. Helpers,
Goal-less callers, self-follows and direct A↔B cycles receive explicit no-follow
results. Transfer checks existing subscribers too and rolls back if the former
open Goal cannot retain its follow. The policy is 64 outstanding claim follows
per Goal, independent of the eight-Wait cap. Longer cycles are not forbidden by
admission; a detected chain of stalled sources is recovery, not promised progress.
Graph mutation holds the tenant fence and refreshes acquisition ownership before
checking any edge, including an existing follow. A former follower becoming the
executor is suppressed by exact Goal, not by chat and not withdrawn: other
Goals in that chat remain subscribed. A valid round-trip transfer can restore
its pending follow after quota and cycle checks. Withdrawn or settled rows never
revive this way. Same-chat Goal ownership rebinds use this same transition,
so changing physical executors cannot strand a previously suppressed Goal.
Attaching a Goal to a Goal-less physical attempt atomically adopts only its
open Goal-less acquisitions, under the same graph fence and cycle checks,
whether the Goal is new or an existing intent being explicitly resumed.
The same transaction adopts this attempt's unowned helpers and live ordinary
Waits, so execution, liveness and result admission share one ownership truth.
Wait declaration fences and refreshes its exact creating run's snapshot, so
concurrent attachment cannot miss a newly committed handoff.
Older attempts, disposed Wait results and card-owned activation keep their
saved identities. Source diagnostics stay in the stored dependency outcome;
follower notices and summaries exclude that operator-only evidence.
Earlier attempts' claims do not become Goal-owned merely by sharing a chat or
causal root; an explicit refresh of the exact work key can adopt them.
Replacing a completed Goal in the same physical turn also requires explicit
claim refresh. A stamped source stall retains bounded structured evidence of
the claim, owner run/Goal/root, latest chat attempt and native handoffs observed,
never transcript content or an inferred "newest Goal" owner.

`goal_dependency_sources` owns registration and immutable source outcomes. Finish,
release, Goal hold/end and chat deletion stamp subscribed outcomes in the same
transaction as the source transition. A failed or clean-ended source without an
exact-Goal native continuation produces factual `owner_not_progressing`, never
automatic takeover. Another Goal's run or card is not proof of source liveness.
Native progress ownership is shared with `goal_handoffs`, including accepted
exact-Goal queued continuations between answer commit and run admission. Source
nonviability reconciliation is a writer command serialized with those queue/run
transitions, not a foreign-session snapshot or a cross-chat asyncio lock.
`goal_dependencies` owns selection and delivery through the existing continuation
queue, writer and supervisor. Scheduling is not receipt: only successful provider
execution of the exact waiting Goal acknowledges its admitted result set. Held
Goals retain results without reopening; terminal Goals retire them; dependent
chat deletion withdraws them even if the chat is restored. Exhausted/ambiguous
carriers surface manual recovery; there is no unlimited retry or new runner.

Migration 0090 creates the dependency schema and claim acquisition identities.
It performs **no legacy interest backfill**, even for apparently running sources
or saved cards. A persisted running marker is not proof of a live executor after
startup recovery. Every `AgentWorkInterest` stays unchanged in the old table as
non-waking audit history; only a new follow creates a `GoalDependency`. This
avoids inventing acquisition identity, receipt or wake authority for old work.
Runtime follows and chat retention never read or write that table. The original
schema is retained: audit rows have no retention guarantee after their chat is
hard-purged. The existing chat FK may cascade-delete them; with FK enforcement
off they may remain as inert historical provenance. Nothing reads those rows or
relies on their presence after purge. No audit-table rebuild or destructive
migration is applied. Completion and release send no follower peer
notice and use no notification latch: immutable dependency outcomes drive
exact-Goal delivery. The retry-safe claim notice and `notification_revision`
remain solely for prompt transfer/revocation interrupts to the former executor.
A separate `transfer_notice_revision` preserves the transfer event identity when
completion or release advances the claim revision before its interrupt is sent.
Ordinary peer messages and ambiguous historical messages remain intact.

The same exact dependency projection supplies drawer, runtime and Goal details.
Deliberate holds use a distinct quiet square; a stalled work source never promises
an automatic dependency wake. Source cards and the Goal owning a live acquisition
show deduplicated, owner-only `needed_by` chat backlinks in their existing details.
These are read-side context, not requests, notifications or new attention.
Exact-chat embeds receive only dependency facts already saved in their own chat,
without foreign-chat enrichment or navigation IDs (including nested outcomes).
Settled dependencies use Waiting's clock and typed outcome in transcript history,
anchored only to a visible segment of the exact receiving or declaring run.
Retiring an unresolved subscription retains safe source identity without inventing
a source result or receiving-run receipt. The owner can **Stop following** one
pending or owed dependency in expanded Goal details. Its authenticated route
submits `WithdrawGoalDependency`: the writer preserves any saved outcome, stamps
`withdrawn`, removes only its queued notices and invalidates its unentered
carrier. Already-entered work is not stopped, but cannot receipt that withdrawn
edge. Source cards/claims, other follows and the open/held Goal are unchanged;
with no handoff left, ordinary settlement or Resume remains accountable.
Repeat registration and transfers never re-arm a withdrawn edge. The bounded unfinished-settlement error
code remains durable, but reads as calm recovery with explicit Resume rather than
an alarm; unrelated execution failures retain their failure presentation.

Persisted plans use the same task validation as plan writes. An unreadable
plan keeps its Goal open, cannot authorize completion, and can be repaired
through a fully validated, revision-checked replacement. Identical normalized
plan writes are revision no-ops.

Provider-native Goal execution is disabled: one Möbius attempt starts one
ordinary provider turn. Legacy native controllers are retired before resuming
their conversation, not recreated in parallel.

Every Goal attempt receives a deterministic hierarchical view even with no
provider history: original objective, checkpoint, current task, ancestor
requirements, direct children, sibling summaries and relevant prerequisites.
The deepest running work selects focus; concurrent branches select their common
ancestor. Other descendants remain stored, not injected. `update_goal` with
no arguments returns the full plan without attaching the run; every write
through it attaches the run first and applies all task edits as one revision.
No model summarizer, delta cache, extra focus record,
or duplicate copy of the incoming message is involved. Agents continue working
in their current run rather than ending turns to refresh context. Task additions and updates operate on the existing record. Completion
is an explicit revision-checked operation with verification evidence and no
unfinished tasks or running helpers. It retires the Goal's fired
Waits without claiming provider receipt, so they do not wake a finished Goal; an open card or armed Wait does not
block it. A green plan alone is not completion.

Workspace `AgentWorkClaim` rows are narrower: they serialize one shared action
across otherwise independent chats. They do not replace a chat's Goal, a
project path claim, or a contribution record; conflating those owners would
make completing one action falsely complete a broader outcome.

### Peer delivery is urgency-aware; agents never poll

Every peer send first persists one durable mailbox row per recipient. Message
meaning (`note`, `finding`, `request`, `blocker`, or `handoff`) is independent
from delivery (`next_turn` or `interrupt`). `next_turn` is the default for every
kind, and every broadcast is `next_turn`: `agent_context_snapshot` injects the
bounded chronological window as one compact `<agent_coordination>` block. An
overflow is explicit rather than silent; required work uses an
`AgentWorkClaim`, whose ownership cannot be lost to message volume.

A direct message explicitly sent with `delivery=interrupt` also triggers one
delivery attempt. A live recipient receives a hidden, durable steer carrier
containing the undelivered peer window in chronological order. The carrier is
reserved in `pending_messages` before provider delivery and moves into the
transcript only after provider acknowledgement, reusing the same exactly-once
cut as owner steering. Its constant-size mailbox cursor is the delivery
receipt, so the next turn does not repeat already-steered notes. The carrier labels the payload as
untrusted peer data rather than owner authority. It never jumps ahead of an
owner message, Wait result, or other product continuation already in the chat
queue. If the bounded window overflows, the explicit overflow marker and its
cursor form one cut: omitted older notes remain owner-visible history but never
surface later behind newer notes and invert causal order.

A helper result that settles while a Codex parent's turn runs travels as a
queued hidden carrier, steered by its cid and recorded delivered in the steer
cut's own commit. Claude leaves routine helper results in their existing durable
Delegation rows rather than interrupting its current command or putting a
carrier ahead of an owner's immediate message. After the Claude turn settles,
the ordinary activity continuation delivers the result; a stopped turn leaves
it owed for the next owner turn. A Codex turn that ends before the steer runs
the carrier as its next turn, whose completed Finalize records it. Until a cut
or completed Finalize, the result is owed. Stop drops a queued carrier, because
the Delegation row still owes the result and the next owner turn's context
carries it.

A helper's delivered result is its latest assistant message's last text block,
plus that message's latest error so a failed or stopped helper stays actionable.
Earlier text blocks in the same message are progress narration, split off by
tool calls or by separate provider items; they stay in the child transcript as
evidence but are not replayed to the parent. As with Claude Code and Codex
subagents, a helper's final message is its report, and the helper system
prompt tells it to write that report last, after any tool calls. One status still reads
report content: a failed run whose text carries the write-review marker
projects as `needs_review`.

An idle recipient is woken only when it has an unfinished Goal. An armed
external Wait remains active but no longer suppresses an explicitly
interrupting peer message: the urgent turn can run now, and the independent
condition still resumes the Goal if it later settles. Owner-input questions,
usage parks, restart holds, and restart drain retain their stronger barriers.
Broadcasts never fan out interruptions. The model-facing network exposes
discovery and send operations, not an inbox read or short poll. A sender that
needs a later result still hands off through Goal, Wait, or `AgentWorkClaim`
ownership instead of keeping its current turn alive to check for replies.
Work-claim transfer and completion notices are the only built-in messages that
select `interrupt` automatically, because they change active ownership.

Historic transcript markers from the retired read tool remain displayable;
that is data compatibility, not a second delivery mechanism.

### Durable waits: observation and continuation are separate

`chat_waits.py` owns command/timer rows and `runtime_supervisors` drives their
30-second due sweep. Command results are explicit: exit 0 is met, silent exit 1
(ignoring whitespace) is unmet, and other unsuccessful results or a 120-second
timeout fail the check. At the deadline, the final check still runs: met wins,
broken reports failed, and only still-unmet expires. Timer due means met.
Cancellation disarms an armed monitor or withdraws future delivery of an owed result;
neither creates a wake. Every committed check outcome emits `chat_wait_changed`,
independently of continuation admission.

The sweep bounds concurrent checks, delivers existing terminal receipts first,
then admits newly terminal results as their checks finish. It serializes wake
admission and owns/joins all check tasks on shutdown; a slow probe cannot hold
ready receipts behind the entire check batch. Transient cancellation markers
exist only while a check is being admitted or run. Durable armed state gates
admission, and process-group cleanup uses the session leader PID even after the
shell has exited while children still hold output pipes.

A terminal result has one deterministic message/run identity. Its delivery
receipt advances only after a successful provider call on the exact Goal's
receiving run, never merely after admission or queue persistence. Unowned Waits
retain chat-wide delivery. Selection, writer admission and acknowledgement all
check the receiving run's Goal; admission freezes the carried IDs in
`ChatRun.admitted_wait_results_json`, and `received_run_id` records the successful
carrier. Success cannot receipt a result that fired after its prompt snapshot.
The activation exception retains its earlier scheduling receipt (`scheduled`).
New ordinary dispositions distinguish `delivered`, `retired_by_goal_outcome`,
`withdrawn` and `withdrawn_after_attempt`; old ambiguous timestamps become
`legacy_consumed`, with no fabricated receiving run and no historical wake storm. A Goal-owned carrier
superseded before proven provider entry uses the existing single retry identity
only with writer-stamped `owner_superseded_by_run_id` evidence;
an unrelated turn cannot adopt its result. Stop/hold still blocks that wake.
Delivery and recovery presentation select the same bounded carrier. After that
retry fails, is interrupted, or completes without a successful receipt, the result
stays owed for the Goal's next authorized turn and presents manual recovery,
never another automatic replay.
A crash after provider execution but before acknowledgement remains ambiguous:
results stay owed, not proof of exactly-once model execution or external effects.
Fresh programmatic continuations share `programmatic_start_blocked`: saved Q&A/sealed input, usage
parks, and manual restart holds retain authority. Exact already-committed,
empty continuations remain attachable; ambiguous partial execution is not
blindly replayed. Legacy source-less Wait rows and stored `auto_continuation`
names remain readable to preserve existing data, not as alternate schedulers.

`Wait completed` means an observed condition is met, not that its follow-up or
Goal completed. A warning means a failed check or unmet deadline, not necessarily
failure of the external work. Goal recovery uses the declaring run and will not
restore a stopped/dismissed Goal. The wait itself is independent: chat Stop ends
a turn/questions/consumer but does not cancel armed monitors. Deletion cancels
armed monitors. For Goal-less waits, the existing undelivered row can still
requeue a notice cleared by Stop; Goal-owned results remain blocked by their
Goal's hold. The ordinary Wait cancel action withdraws armed monitors and
fired-but-unreceived follow-ups through the chat writer, ordered with provider
admission and success receipts. It returns `withdrawn` before any attempt, or
`withdrawn_after_attempt` when every admitting attempt has ended without a
successful receipt, including resolved provider-limit pauses (`parked_notified`).
The latter stops future delivery; it never retracts earlier
provider input or tool effects. A live or unresolved admitting run returns
`not_withdrawable`; an existing receipt returns `already_delivered`. The read-side
`can_withdraw` projection shares this eligibility check, but the writer rechecks
it at mutation. Withdrawal also removes its queued result notices, interrupts
exact never-admitted Wait carriers, and clears their live-message pointers in
the same transaction, without stopping unrelated turns. Delivered history stays
unchanged and Restart-activation Waits
remain card-owned. Do not broaden Stop silently while cleaning up the
implementation.

The ordinary Wait lifecycle remains:

| Event | Armed monitor | Fired, unreceived result |
| --- | --- | --- |
| Stop / owner hold | Keeps observing | Kept owed; no automatic Goal reopening |
| Later owner continuation of that Goal | Unchanged | Eligible for that exact Goal's successful receipt |
| Explicit Goal outcome | Keeps observing | Retired, not delivered |
| Stop waiting / Stop follow-up | Withdrawn without a wake | Future delivery withdrawn before admission or after all attempts end; live/unknown attempts must settle first |
| Chat deletion | Withdrawn in lifecycle transaction | Existing supervisor cancels on observing deletion |

Deletion/restore timing for ordinary results is unchanged: restore before the
supervisor observes deletion can retain an owed result. Goal-less waits also
retain their existing Stop behavior. Neither is a new cross-chat dependency
policy: dependencies share the handoff projection and exact-Goal receipt seam,
but retain their own source-outcome and withdrawal lifecycle.

History markers derive from durable wait rows, using the runs that carried them
and timestamps only for legacy ones; no duplicate outcomes are written into chat messages.
A marker has one place for good (`turn_results.py`): it leads the first reply
whose run carried the result, from the moment provider admission froze it in
`ChatRun.admitted_*_results_json`, and stays there whether that run succeeds,
fails or is retried, and whatever later becomes of the result. Until a run
carries it, the result is owed work, shown above the composer, and has no marker. The admitted run's lines also travel in
the runtime read (`turn_results`), so its reply shows them before it has a row,
and the composer lets go of the waits it carries at the same moment. The server
says whether a marker leads its answer or closes it (`woke_answer`); a decision
the declaring run got back from its own call never leads that run's reply.
Retirement/withdrawal markers of a result no run carried keep their disposition and stay beside
the declaring answer or another visible answer of their owning Goal, never an
invented recipient. They cannot become an answer's starting cause. Legacy
ambiguous receipts and the activation scheduling exception retain their prior
placement, a restart's activation wait beside the one run it starts; a page
with no visible owning answer omits the non-waking marker.
This currently scans terminal history. Measure before adding a history index.

Focused contracts live in `test_chat_waits.py`, `test_wait_check_processes.py`,
`test_wait_recovery_admission.py`, and frontend `waitHistory.test.js`.

### Tool output rendering

Tool runs are **grouped** so the reader sees at a glance what is running vs finished
(`ToolActivityGroup` folds adjacent runs into one collapsed-by-default card; per-tool
status only ever goes `running → done`, with failure derived from a nonzero exit
code, never a block status). Output is **lazy**: the chat-load payload ships a reduced
form (outputs over ~4KB are dropped to a length marker in the `routes/chats.py`
serializer), and the FULL output is fetched only when the block is expanded (`GET
/api/chats/{id}/tool-output`). Small outputs stay inline; live streaming is unchanged.

### Chat summary + continuity contract

Each chat maintains a **growing per-chat note** at
`/data/shared/memory/chats/<chat-id>/index.md` — a one-line name (frontmatter
`description`, mirroring the chat title), a short replaceable `## Summary`, and
an append-only journal stored under `## Digest`: sparse entries for decisions
and findings, recorded when they happened, not a full record. The **working
agent authors it** as it works,
by writing a marked chat-note block (`[[mobius:chat-note]]` JSON
`[[/mobius:chat-note]]`) in its reply text; there is no chat-note tool, so a
save costs no extra model request. `ChatEventSink` withholds every block from
the live stream and the transcript and saves each valid one as soon as its
text item is complete (`backend/app/silent_chat_note.py`): `title` renames the
chat unless the owner locked a name, `chat_summary` replaces the Summary, and
`digest_entry` appends one timestamped journal entry. Neither layer has a
length cap. `save_checkpoint` admits only the chat's live run
(`AuthorizeCheckpoint` in the writer actor), then rewrites the file atomically
under the chat's transition lock (`backend/app/chat_continuity.py`); a
malformed or refused block, or a marker left in the shown text (inside a
fence or not alone on its line), is reported once at the chat's next turn. The
instruction lives in `skill/core.md` and the helper prompt; a chat whose
prompt snapshot predates it, or a custom prompt, receives it with each turn.
Confined app and project agents keep no chat note. There is no summarizer model, second store,
or format version; a missed save simply leaves the note older, and the
transcript remains the source of truth. This note is **core continuity** — it
exists and is useful even when the Memory app is not installed. Its consumers:

- **Short-term continuity into new chats.** A fresh chat opens with only the gist and
  whole Summary of the 10 most recently active chats
  (`backend/app/memory.py`); the fenced path lets the agent deliberately open a
  relevant full note. Facts and journals are not injected.
- **Knowledge graph (installed Memory app).** The app requests structurally
  redacted chat text through its declared API permission, writes a complete graph to
  a same-filesystem staging tree, and atomically advances a JSON `.ready` pointer to
  an immutable generation containing `mocs/`, `notes/`, and `graph.json`. Its confined
  reader pins one generation and returns cited snippets on demand. The graph is not
  platform code; base boot provisions only the per-chat summary surface
  (`backend/scripts/init_chat_summaries.py`).
- **Reflection.** Without the Memory app, the per-chat summaries are what Reflection
  reads.
- **Compaction + provider switch.** Neither depends on the note: both read the
  transcript, which Möbius always keeps. Manual compaction synthesises from the
  transcript after the chat's newest briefing (or the whole transcript when there
  is none), with the summary and journal as guidance. The direct handover below
  adds the summary and journal beside the newest messages.

Two agent mechanisms with similar names deliberately remain separate.
`app.background_agents` resolves the owner’s primary/fallback ordering for
scheduled agents; installable jobs such as Memory receive the non-secret system
choices through their scoped `job-context`, then apply any explicit app-local
override. Memory executes those choices through its own tool-free,
temporary-directory text boundary because retrieval and consolidation must not
gain coding tools or depend on another app. `providers.helper_agent_settings`
instead holds the owner's choices for helpers, the bounded tasks an agent starts
from a live chat with `spawn_agent`: one switch and default model per provider,
set on that provider's page in Settings. Turning helpers off for a provider
therefore does not enable, disable or reconfigure Memory.

### Provider switch (direct handover)

Sessions are not portable across providers, so switching provider mid-chat uses
a **direct handover**: the composer confirms and POSTs the target
provider, model, effort, and a stable switch id to
`/chats/{id}/provider-switch`. A successful response is explicitly versioned as
`provider-switch-v1` and echoes both the switch id and target provider; a generic
2xx response is not authoritative. The bodyless `/chats/{id}/compact` route
remains as a rolling-upgrade bridge for older clients that compact and then
PATCH the provider.

No provider is asked to prepare anything. `direct_handover.py` assembles the
handover from state Möbius already owns: the newest transcript messages, word
for word, filling a fixed budget newest-first, with the chat note's `## Summary`
and journal beside them. When older messages are left out and the chat was
compacted before, the newest model-written briefing comes too, as the account
of that history. A switch therefore takes the same moment whatever the chat's
size and works while either provider is out of allowance. The handover is
bounded: a part that does not fit keeps its newest paragraphs (a briefing keeps
its start) and says what was left out, and the replayed block points at the
original messages, so nothing is omitted silently. The same builder reseeds a
session that cannot be resumed and recovers, once, an oversized session. The
writer actor then stores that handover, changes
provider/settings, clears the outgoing session, and supersedes outgoing
`parked`/`resume_pending` runs in one conditional transaction; sends, settings
PATCHes, app-chat PATCHes, and auto-resume share the same per-chat transition lock,
while a transcript change after the handover was built invalidates the commit. Provider-switch UI
state is keyed by chat outside the keyed `ChatView`, so navigation cannot unlock a
handoff or lose its idempotent retry id. The handover is replayed into the incoming provider's first
real turn as a `<compacted_chat>` block, so the new agent continues rather than
starting cold. Same-provider model swaps skip the handoff because their session
context is preserved. A usage-limit or credits pause offers the switch on its
card, and the switch row offers the paused turn's own Resume, so interrupted
work continues on the provider the chat moved to. A session that is lost or
retired restarts from the same handover (`_build_resumed_context`). `/compact`
remains the owner's way to have a model condense the context.

### Staying aligned (enforcement)

This section is the **owner-authoritative source of truth** for chat UX; the
gitignored `CLAUDE.md` / `docs/*` copies must not diverge from it (when they do, this
wins). Alignment is currently enforced by the tracked unit and Playwright lock-in
specs above plus `chatContract.js`'s pure geometry predicates. Three additional
harnesses have been designed but are **not present in this repository yet**: a
runtime chat-contract monitor on the live shell (`208`), a deterministic chat-states
gallery with geometry goldens (`209`), and an SSE event-replay harness (`210`). Do
not cite those planned harnesses as current coverage. Changing a rule here means
updating a matching tracked test in the same change.

## Stop-chat contract

Stop only interrupts the running turn. It never resends or starts the owner's queue: the messages the owner typed stay queued and visible, the composer keeps the owner's draft, and those messages wait for the owner's next send. Two sends release them. An empty Send (`POST /messages` with `continuation: "queue"`, offered as "Send queued messages" on the queue tray, and by Enter in an empty composer, while no turn runs) releases them as owner input of that moment, so they take exactly a typed message's admission: they start now as the same combined turn the queue would drain into, released in the commit that starts it (`PromotePending.owner_send`), so a refused start leaves them held; or, while a turn, restart drain, activation or auto-resuming provider-limit park owns the chat (the rule the typed send shares, `chats_stream._input_must_queue`; the empty Send always waits for such a park, since it only releases the owner's own rows), they rejoin the ordinary queue (`ReleaseHeld`) and drain after that work. When nothing is held any more (another device already sent or cancelled the rows) the empty Send answers `duplicate` rather than an error. Released rows keep their queue order, so a hidden machine row queued ahead of them runs first. A typed message runs alone first, and the held messages drain after that turn, whether the chat was idle or another turn (for example a Wait or helper result) was running. A shared browser guest cannot send the owner's queue (403): it would run as the owner's work, outside the guest's revocable grant, and a guest's typed message never releases the owner's holds.

`backend/app/chat.py:stop_chat_for` snapshots the generation, calls `bump_run_generation(chat_id)` before killing handles, registers `_clear_after_terminal_generation` when handles exist (a Stop repeated while that same turn is still finishing (no newer turn holds the starting reservation or has replaced its broadcast) neither bumps nor rewrites it, so the stopped turn still saves its reply; a Stop that finds the restart drain still interrupting that exact turn (`draining`, the drain's `interrupted` record and its `_park_handoffs` entry for the generation just before the current one) takes it over the same way: it keeps the drain's fence, records the outcome as `stopped` and moves the park handoff into `_stop_drain_takeovers`, so the drain, finding its own handoff there, closes the run as stopped instead of parking it to resume after the restart (the turn's own teardown also removes the `_park_handoffs` entry, so its absence alone never closes a run). The storage pause needs no takeover: it holds the transition lock, so Stop runs after its park and ends the parked run), then settles the queue under `chat_queue.get_lock()` through the writer's `HoldPending`. The owner's rows (`continuations.is_owner_typed`: visible rows not positively marked as another sender's, so rows queued before owner input was stamped count) survive, marked `held`. `AppendPending` marks a visible row the owner, an app or a guest did not send (an agent token's) with `_agent_input`. Stop drops a row an app, a browser guest or an agent queued, a queued helper result (its Delegation row still owes the result) and a retired Goal control; a helper's queued answer and other hidden machine carriers stay queued, unheld, with their own delivery semantics. It then cancels any live `app.questions` pending question and calls each runner handle's `stop(timeout=2.0)`. If every handle stops it unregisters them and finalizes the broadcast (discarding `_starting`); the stuck run-marker is cleared via the actor only on the no-handles path — active handles hand that clear to `run_chat`'s finally block. If any handle times out it leaves the registry entry and broadcast intact for runner-side teardown and returns `stopped=False`, and the frontend keeps the stream attached. The terminal setup-error cleanup (no owner, auth error, unsupported provider) settles the queue the same way.

A held row is never promoted by itself and is not runnable work: `continuations.has_runnable_pending` (any row not held) replaces "the queue is non-empty" wherever that meant work waiting to run (busy and compaction checks, a compaction pause continuing, machine continuations, quiet card closes, the idle-queue sweep's head). `PromotePending` promotes only unheld rows. Holds are released in one way (`continuations.release_holds`, which also stamps the release time as the rows' owner input, so a Goal the Stop paused may resume) from three places, one per owner action: the empty Send that starts now (`PromotePending.owner_send`, atomic with its start), the empty Send that queues behind other work (`ReleaseHeld`), and `PromotePending` starting a row with positive owner proof (`continuations.releases_holds`: an owner-typed row carrying the `_owner_input_at` only the owner's send stamps; a legacy unstamped row is held but never releases), so the held rows drain after that message. Machine continuations (`StartContinuation`, which delivers Wait and Goal-dependency results) and peer steering skip held rows rather than wait behind them; automatic steering of a new owner message does not, so that message queues and releases the holds at its turn. A held row that reaches the transcript (a steer, a promotion) loses its `held` mark. An empty Send restores an archived chat like a typed one. The generation bump remains the key invariant: a dying `_run_chat_impl` rechecks ownership in its terminal path and after Stop resolves to `STALE_NO_ACTION` (or the Stop-handoff cleanup), never promoting pending or scheduling a continuation. By construction no client-side copy of the queue exists to lose or send twice.

`frontend/src/components/ChatView/ChatView.jsx:handleStop` guards against double clicks, bumps `fetchGenRef` (the stream-end refetch is skipped while Stop runs, so older server state cannot overwrite the partial it promotes), posts `/api/chat/stop` and confirms idle through the runtime read, whose `pending_messages` (now `held`) it hydrates. It hydrates the server's queue after a failed Stop too, since the server settles the queue before it interrupts the turn. The tray then says the held rows wait for the owner (true after Stop and after a setup error; with rows queued since, it counts the held ones and says the rest send after the turn), and while no turn runs (`queueAwaitsOwnerSend`) it offers "Send queued messages" (not to a shared-browser guest, whom the server refuses; the guest's tray says the rows wait for the owner); the composer keeps its mic for the owner and guest alike. A held row never stays reserved for a steer a Stop ended: it shows in the tray again. A refused empty Send shows the server's reason and leaves the queue as it was. When a message with owner proof starts (the server's stamp, or a row this device just typed), the client releases its local holds as the server does (`usePendingQueue.promoteManyByCid`), and an accepted empty Send clears them all (`releaseHolds`). The endpoint `backend/app/routes/chat.py:chat_stop` still answers `cleared_pending_cids: []`: an older cached client resends only what that lists, so it never sends the kept queue a second time.

A per-chat Stop also returns `stop_receipt: {chat_id, run_id}` when it ended run `run_id` (every handle stopped, or with no process the run was durably closed) and settled the queue behind it (owner rows held, others dropped); with no running run, `run_id` is the chat's latest idle run (`null` if it never ran). That is all it certifies. Work that runs afterwards, such as a Wait outside a Goal firing, a helper result, or an owner send, starts a different run, so app cancellation binds to `run_id` and treats any later run as newer work. The receipt is `null` for an unconfirmed Stop, the global sweep, a Stop whose writer boundary (`PrepareChatStop`) failed (Stop still holds the queue and interrupts the provider, but answers `stopped: false`; the client does not retry by itself, so until Stop is pressed again the Goal is not held and a linked activation is not cancelled, since that boundary alone does both), a Stop that left the queue runnable (a preserving caller or a failed hold), or a Stop whose run close did not persist. `run_id` is the chat's latest `ChatRun` as read by the writer's `PrepareChatStop` (`ChatStopPrepared`) inside the transition lock, carried out through `chat.py:ChatStopOutcome.receipt`; it is never re-read after the interrupt, since a status read after Stop releases the lock may already name a successor. `ChatStopOutcome` unpacks as `(stopped, receipt)`.

The owner's explicit Stop (`chat.py:stop_chat_tree`, used by `/api/chat/stop` and a review's Stop) then reaches the chat's helpers under the same hold of the chat's transition lock (`delegations.stop_helpers_under`), so no helper result can wake the chat, and no helper can be admitted, between the chat stopping and its helpers being reached. It cancels each direct helper still working, with everything below it, and lists only those in `cancelled_delegations`; a helper whose turn ended, or that waits for its parent's answer, keeps its result or question. Every helper it reaches, at any depth, records its latest run in `Delegation.stop_boundary_run_id`. While that run (or a planned-restart or limit continuation of it) is still the helper's latest, the helper is held (`delegations.held_at_stop_boundary`): no wake, park sweep, orphan reattachment or other automatic start runs it (`delegation_recovery_allowed`), and its result does not wake its parent. A helper reached before its first run records `STOP_BEFORE_FIRST_RUN` and is held, its startup intent kept, until the helper above it is resumed (`ensure_delegation_started`). The parent's answer to its question, a follow-up, the owner's message or a manual Resume starts a newer run and so ends the hold; an explicit retry of a parked attempt (`retry_limit_park`) clears it. Whether a direct helper is still working, and so is cancelled and listed, is decided under that helper's own lock, and the walk visits every branch even when one does not stop in time. A message to a helper whose parent helper is held is refused with `parent_helper_stopped` until that parent is resumed. The hold only removes later automatic work, so the receipt above keeps its meaning; Stop's helper walk does not change `stopped` or `stop_receipt`.

## Owner questions

Owner questions have one advertised lifecycle: the provider-neutral
`mobius_control.owner_input` tool records a durable request without ending the
turn, the turn's end shows it to the owner, and the owner's answer starts
exactly one continuation. Codex turns set `tools.experimental_request_user_input.enabled=false`
to exclude the native tool in every collaboration mode; Claude turns disallow
both `AskUserQuestion` and `request_user_input`. This is a
capability invariant rather than a prompting preference: agents cannot choose a
visually identical provider-native card that waits inside a process and then
settles without the promised continuation. The provider-native bridges remain
only for compatibility with a provider session that already emitted the old
tool call; they are not part of a new turn's inventory.

`backend/app/pending_questions.py:PendingQuestion` and the module-level registry
in `backend/app/questions.py` (`get`, `claim_if`, `cancel`) therefore serve only
that legacy in-process bridge. Durable cards instead persist
`pending_question_id` and `response_mode:"continuation"`; their answer path is
owned by the saved owner-input route and writer transaction described below.

The answer POST is intercepted before normal send handling in `backend/app/routes/chats_stream.py:send_message` whenever `body.answers` is truthy. The shared bridge registers the pending owner before save-before-broadcast can expose its card, so the route checks that exact owner immediately; after a process restart it instead recovers from the durable question block. For a live provider question, the route checks `question_id` identity when supplied, persists the answer FIRST through the writer actor's `AnswerQuestion`, then `questions.claim_if(chat_id, pending)` before resolving the future. That ordering is load-bearing: a concurrent Stop can cancel and pop the pending entry while the answer write awaits its ack, and resolving a cancelled/superseded future would feed the answer to the wrong SDK call. On success the route publishes `answers_applied` and returns `status:"answer_delivered"` plus `answer_turn:"same"`, which `useStreamConnection.js:sendMessage` treats as terminal for the POST without reconnecting the SSE. Durable-question recovery instead returns `status:"started"` plus `answer_turn:"new"`. The dedicated `answer_turn` field owns frontend row/bridge semantics; the status fallback exists only for rolling compatibility with older backends. A stale/missing pending question returns `410` rather than falling through and sending the answer as a new user turn.
**Question settlement invariant:** live stream items, a persisted partial, and the settled transcript are alternate sources for one active assistant row. An in-process answer resumes that same row; the live-to-durable handoff preserves the question, its answer, and all pre/post-answer thinking, tool, and text blocks in event order without hiding, duplicating, or reordering them. Only a recovered answer with `answer_turn:"new"` creates a separate hidden continuation. Unknown future modes fail closed to a separate boundary so an existing question row is never overwritten.

Three frontend gates must stay aligned. `AssistantReply.jsx` renders live and saved question blocks through `MsgContent.jsx`, which passes `QuestionCard` a `disabled` prop based on durable question identity and answerability—not global streaming state (the runner is paused while the turn is still active). `ChatView.jsx:doSendSilent` allows submissions carrying `resolvedAnswers` while a turn is active (`hooks/useTurnPhase.js` holds the one record of that; the open stream is the only other evidence), uses `sendSilentInFlightRef` as the synchronous double-submit guard, optimistically patches message + stream question answers, and sends a hidden message with `answers` + `question_id`. Persistence identity lives in `chat_writer.py`: `apply_answers_to_last_question()` writes by exact `question_id` when present, and both the live-snapshot and final-merge paths carry existing answers forward by `events.question_block_key()` so later streaming snapshots don't wipe them. Do not key answer carry by block position, do not resolve the pending future before the writer ack, and do not make live cards inherit global send/stream disabled state.

### Saved owner-input pauses

Every agent-authored owner input, ordinary question, approval, restart and secret alike, is
asked through `mobius_control.owner_input` (`POST /api/chats/{id}/input-requests`;
`mobius_control_mcp.py call owner_input` is the command-line fallback), which
records a durable request and never ends the turn (see the request list
below). This is an application decision, not the provider's sandbox-permission
or clarifying-question protocol. When the turn ends by itself, the platform
shows the owner every open request; nothing is added to the transcript. No SDK
future or held HTTP request is involved. Recording is neither an answer nor
consent, and no request bars a turn. Platform-authored key-request and vault
Unlock cards (`POST /api/chats/{id}/key-request`) and shared-project deletion
confirmation cards retain the saved-card path: the server writes their exact
scope, their own tap settles them, and saving ends the turn. Those cards, cards saved by an earlier release
(a lone approval, restart or secure-input card, or an old question card) and a
native provider question are **barring**: their
marker blocks normal sends and queue promotion until owner response or Stop,
with no human timeout or idle agent. A helper's `ask_parent` question and
these saved cards are the results that still end a turn at a tool boundary
(Claude's PostToolUse hook, Codex's `POST /api/chats/{id}/turn-end`, the
sink's recorded receipt or saved key card).

`Finalize` preserves the exact still-open continuation marker.
`FinishRun` also preserves it except on explicit Stop; neither resurrects a
marker cleared by an early answer. Normal question recovery resumes an idle
chat from the saved card. A fast answer while the publishing turn is still
active instead atomically saves the answer and queues a hidden continuation
through `AppendPending`; ordinary terminal draining starts it exactly once.
Its `answer_turn: "queued"` tells the client to preserve the current streamed
row until that queue promotion (unlike `"new"`, which has already started).
Both answer paths use `answers_applied` and identity-keyed answer carry.
Native question futures retain their existing answer/cancel behavior and
share the same open-card slot as a compatibility path for existing sessions.

**Owner-input request list** (`owner_input_requests.py`; the contract, the
per-kind entries, answer paths, Stop behaviour, guarantees and known debt are
in `OWNER_INPUT_REQUESTS_DESIGN.md`). An agent records what it needs as
durable rows through the top-level `owner_input` tool without ending its turn.
When a root run completes with no barring card, the `ShowOwnerRequests` writer
command stamps each open row's `shown_revision` (pushing only for a revision
not shown before); a turn parked on a provider limit (`usage_limit`, `rate_limit`, not a short
automatic retry) shows the same way, as does a short retry park once the
continuation sweep gives up on it and leaves it to the owner's Resume, and
a reword of a row already shown is shown at once. The owner's view is a projection of the open, shown rows
(`owner_requests` on chat detail and `/runtime`, pushed whole as
`owner_requests_changed`), drawn as one block that always ends the
conversation, below the reply being written and above only the current
answer's footer line, never saved; it steps aside while a turn runs, unless
the owner is answering, and comes back below the reply. The owner settles each request on its own by id and the
revision shown (`POST /api/chats/{id}/input-requests/answers`, `.../{request
id}/restart`, the sealed submit); one predicate, `offered`, guards every path,
and each settlement that reaches the agent is one hidden continuation whose
`owner_answers` (each with the request as asked and the option ids chosen)
the transcript draws as the answered block, greyed, where it was asked. Only
the owner settles
an approval, restart or secret. On an approval and a one-choice question a
picked option is the whole answer (a pick sent with text or files is refused),
and a pressed restart reads as restarted once the activation check sees its
restart happen.

Only `pending_question_id` bars: a key card, a card saved by an earlier
release, a native provider question; every admission and recovery guard reads
it alone. Open requests never bar; waiting projections
(`questions.owner_waiting` over one of two named readers:
`owner_input_requests.needs_owner_chat_ids` for the owner's attention, which a
mute clears, and `owner_waiting_chat_ids` for the chat's lifecycle, which it
does not) read the rows, and while a barring card is pending no block is shown.

The settled requests reach the root agent (never helpers) at the next turn
start; the full open list goes again only where the agent's context lost it
(a new provider session, a turn after a compaction, and in-turn after a
compaction through `compaction_context.py`), and an owner message steered
into a running turn names the open keys.

Options of saved cards (not of requests, whose every answer reaches the agent)
may explicitly set `on_answer: "close"` (default `"resume"`).
Every newly saved option receives an immutable ID; the browser sends actual
selections in `selected_options`, keyed by subquestion ID, alongside the normal
prompt-keyed `answers`. Free text, including text equal to an option label,
never acquires option authority. Every subquestion must select only close
options for quiet settlement. `AnswerQuestion` atomically records the answer,
selection and `answer_turn: "none"` receipt without inserting a user message or
starting an answer turn. That whole receipt survives live/terminal snapshots;
exact retries acknowledge it without clearing a newer card. Existing queued
follow-ups use ordinary idle admission or the publisher's terminal drain.
Stop remains authoritative and quiet closure cannot revive stopped work.

Quiet closure cannot strand an approval's exact work claim: a card whose
`action_key` still names an active claim needs a reply so its agent can
complete or release the claim; conflicts preserve the card and choice.
Legacy save-only answers cannot bypass typed-card semantics: the writer checks
its actual matched card, including unkeyed requests racing a newly saved card.
The frontend settles quiet replies without replacing the stream, touching the
composer, or arming a response-follow latch; outbox replay uses the existing
settlement subscription to refresh authoritative card detail.

`chatOutbox.js` owns browser-local message and answer delivery. Its tray/card
projection never advances the transcript before authoritative acceptance.
A background message rejected by the server keeps its exact body as a retired,
recoverable local copy: it is not eligible for automatic replay. Retirement's
cleanup token authorizes physical deletion; retaining a failure without that
token is also understood by older open tabs, which skip it. Explicit Retry
reuses the same body and client identity; Discard removes only the local copy.
Both transitions use the existing outbox transaction and replay lock. No
separate failure database or logout lifetime is introduced. The server's queue
continues to own turn ordering, and each question card owns its answer draft.

Platform restarts are an `owner_input` request of kind `restart`. The caller
supplies no command, commit, or option identity. When the request is shown,
the server derives an immutable action from the relevant committed
restart-loadable source and the current boot into the request's one
activation wait (`activation-<request id>`, refreshed by later turn ends until
pressed); the owner gets one **Restart now** button beside an ordinary
written reply (a card saved by an earlier release keeps its typed card and
server-generated option id). A pressed **Restart now** is an owner action dispatched by the platform,
not a synthetic Yes message or a new agent turn. Written feedback atomically
cancels that card's activation wait and queues a normal continuation without
granting restart authority. The durable execution claim precedes the side
effect and is at-most-once: a lost acknowledgement or ambiguous death is
reconciled against boot evidence, never blindly replayed.

Each restart card links to a typed activation wait naming its physical run,
Goal root and originating boot. Startup captures one immutable ready-boot
receipt after database and writer readiness; any later receipt wakes every
linked chat independently, including when the restart originated in Settings
or another chat. The resumed agent verifies whether its changes loaded rather
than duplicating that judgment in the wait with file-version checks. A linked
activation barrier keeps an **approved** restart's interrupted work ahead of
later queued messages until its writer-authenticated continuation owns recovery.
Legacy version-1 cards that choose **Not now** leave the activation monitor
armed for a later restart but release ordinary owner input
immediately; a passive monitor never suspends the chat. Platform activation
waits do not expire on an arbitrary wall-clock deadline: they remain open
until the owner responds, a later boot wakes them, or their owning work is
cancelled. Stop/dismissal also cancels a met-but-undelivered linked
activation wait; ordinary question,
secure-input, manual-crash, usage and unrelated wait barriers retain their own
lifecycle.

Sealed inputs are an `owner_input` request of kind `secret`, shown with safe
`secure_input` metadata (on cards saved by an earlier release, on the block,
rendered by `SecureInputCard`). The request row holds only prompts, labels and
the pre-authored consumer. The turn end that shows it (on an earlier card,
`QuestionCommit`) atomically creates a private `SavedSecureInput` row (keyed
by the request id, or by the card id on an earlier card) containing only
command/cwd/action/status, never values or a saved agent environment. Values
go only to `POST /api/secure-inputs/{chat}/{id}/submit`, claimable only while
the request is offered at the revision the owner filled in.
`ClaimSecureInput` commits pending → consuming before backend-owned execution;
values travel solely through RAM/stdin, output is discarded, and execution is
limited to two minutes. `SettleSecureInput` commits a fixed safe result, answer
and one hidden continuation together. Plaintext answer routes cannot settle
sealed cards. Shared `start_queued_owner_continuation` and the ordinary terminal
drain own waking, not a separate agent scheduler.

Stop cancels owned process groups and suppresses continuation. Startup and the
existing recovery cadence settle orphan execution claims as outcome-unknown;
neither ever repeats the consumer. Pending cards survive restart indefinitely;
submitted values do not. Existing transient requests and explicitly approved
reveal preserve their live one-use behavior, not a persisted secret path.

## Chat persistence — single-writer actor

Transcripts are position-addressed `ChatMessage` rows; `transcript_rows.py`
is the transaction-local read/write primitive. Optional message IDs never
replace `(chat_id, seq)`. Creation goes through `chat_writer.create_chat`.
The rows are each chat's only transcript copy: migration
`0123_retire_transcript_mirror` (now below the upgrade floor) converted any
chat still without rows and retired the earlier whole-transcript
`chats.messages` column, so a commit
touches only the changed rows plus one small `has_messages`/`updated_at`
update. Search entries and purge cleanup are schema triggers. See
`TRANSCRIPT_STORAGE_DESIGN.md`.


All chat-domain mutations — transcript writes, run-markers, question rows, answers, finalize, error-persist — route through the single-writer actor in `chat_writer.py` as **domain commands** (`PersistTranscript`, `QuestionCommit`, `Finalize`, `PersistError`, `AnswerQuestion`, `Barrier`, `DrainAndStop`). Every command allocates an ack `Future`, but only the strict paths (`QuestionCommit`, `Finalize`, `AnswerQuestion`, `Barrier`, `DrainAndStop`) *await* it (commit-before-ack); `PersistTranscript` and `PersistError` are submitted fire-and-forget — `PersistTranscript` additionally coalesces rapid streaming snapshots, while `PersistError` does not coalesce. One dedicated thread owns the SQLAlchemy session and a FIFO command queue; async callers submit a command and await its `Future`. The blocking `db.commit()` (which SQLite's `busy_timeout` can stall up to 5s) thus never runs on the event loop, and the actor never touches asyncio or `ChatBroadcast` (those stay loop-owned).

The two commands that accept a new user message, `StartTurn` and `AppendPending`, also stamp the accepting chat's own pending `/start` binding admitted in that same commit (`app_chat_scopes.admit_scoped_first_turn`, `AppChatScopeStart.admitted_at`), with one conditional UPDATE that never creates a binding. `POST /api/app-chats/start` therefore never needs to infer admission from messages or the queue, which an owner Stop or queued-message removal can erase. The command `/start` itself issues carries its exact `(app_id, scope)` (`scoped_start`, set through a private `SendMessage` attribute no request can supply); for that command the UPDATE must match the live, not yet admitted binding or the writer rolls the whole command back with `ScopedStartRefused`: a cancel that commits after `/start` timed out still fences the queued command (409 `scope_cancelled`), and a retry's second command after an earlier timed-out one admitted the turn answers `reused`. Ordinary sends carry no identity and are never refused.

Streaming state lives in its own `chat_live_assistants` row, exposed on a Chat instance as `live_assistant`: `PersistTranscript`/`PersistError` replace only that bounded snapshot. A separate column on `chats` is insufficient: SQLite rewrites the overflow payload of a row even when only a small column changes. The snapshot writer does not update the historical row unless the active assistant identity actually changes. Read routes overlay that current assistant on immutable history. `QuestionCommit` merges the card into history before broadcast, `Finalize` performs the terminal merge and clears the live value, and startup reconciliation performs the same merge after a crash. This keeps one-second crash-resilient snapshots without quadratic transcript rewrites as chats grow. The live table has one primary-key row per chat, cleared in the same transaction as finalization/recovery and reclaimed with the chat's existing retention lifecycle. Migration `0045_chat_live_assistants` copies prior snapshots in SQL and drops the old column; it does not decode whole histories in Python, change save cadence, or introduce a concurrency cap.

Settled transcript reads have a separate bounded presentation contract.
`GET /api/chats/{id}?compact=1` keeps prose, cards, distinctive image-view
beats, and small collapsed activity metadata, but replaces each multi-step
thinking/tool run with an `activity` reference into the immutable stored
message. While a run works the shell shows all its work, above a message the
owner sent meanwhile too; once the run ends the work folds into one block above
each answer, except a failed service or app call. An `activity` ends at each
such call and carries its tool and thought counts, so the block holds and
counts the same steps before and after the reply is saved;
`backend/tests/fixtures/reply_moments.json` holds the cases both sides are
tested against. Repeated steps are bounded by activity variety rather than raw
call count. Only an explicit disclosure resolves that exact range through
`GET /api/chats/{id}/activity-detail`; the live assistant stays self-contained.
Mounted runtime reconciliation uses `GET /api/chats/{id}/runtime`, whose ORM
projection raiseloads every unrequested field. Both projections carry `updated_at` as the
detail-snapshot version. On activation, a retained ChatView reads the runtime
projection first and reuses its painted transcript only when those explicit
versions match; a missing or changed version fails closed to the compact detail
read. Any local, streamed, or paginated message-cache mutation clears the
cached version until a complete detail response proves it again. These are read
projections, never a second persistence format: provider context, recovery,
export, and writer commands continue to use the full transcript.

Chat detail still reads the historical JSON once. Its usual recent/older page
is bounded by message count; restoring a saved anchor intentionally includes
one predecessor and the authoritative tail to preserve exact reading position
and live-reply reconciliation. Historical Goal cards find their final answer
in the full transcript metadata, then hydrate plans and handoffs only for the
requested half-open message window. The displayed plan comes from the durable Goal record; its explicit outcome
is independent of the physical attempt. Changes checks only chat identity before its
writer barrier, then rechecks active-chat access and reads the transcript once
after the barrier. `test_chat_entry_read_cost.py` protects these read budgets
and ownership semantics without flaky wall-clock thresholds.

- **Commit-before-ack (strict paths):** the caller's `await` on `QuestionCommit`/`Finalize`/`AnswerQuestion`/`Barrier`/`DrainAndStop` doesn't unblock until the commit succeeds; `PersistTranscript` and `PersistError` are fire-and-forget (submitted without awaiting the ack).
- **Questions commit-before-broadcast:** a question row is durable before its SSE push fires, so a reconnect's catch-up burst always finds it.
- **Concurrency invariant:** ack `Future`s are NEVER resolved while a producer lock is held — collect `(ack, value)` under the lock, resolve after release — so even a synchronous done-callback that re-enters `submit()`/`stop()` can't deadlock. Do not move an ack resolution back inside a `with` block.
- **Queue ordering:** every `pending_messages` write advances `Chat.pending_revision` in the same commit (`_replace_pending`). Every response or event that carries the queue, or acknowledges a queue write (queued send, edit, cancel, steer cut, promotion), carries that revision. The browser keeps the newest revision it has seen and ignores a whole list read at an older one (`usePendingQueue.hydrate`), so a list read before a cancel cannot bring the row back and one read before a confirmed send cannot drop it.

**GUARDRAIL — never write `Chat.messages` / `Chat.live_assistant` / `Chat.pending_messages` directly** from a request handler or SDK runner. SQLite WAL serializes commits but NOT the app-level JSON snapshot READ: two readers both see the pre-write snapshot and one silently overwrites the other (the lost-update race the actor closes). The only justified direct writer is `reconcile_interrupted_chats` (`chat.py`, runs at boot before the actor starts); all runtime writes otherwise pass through the actor.

## Multi-pane workspace

The shell ships a responsive tiled workspace. Wide layouts can show several
chat and app surfaces at once; compact layouts project the focused pair; phones
keep the same durable workspace but present one practical surface at a time.
The shell decides geometry from the available content rectangle—callers express
placement intent and never encode pane ids, split directions, or breakpoints.

### State and ownership

`frontend/src/components/Shell/paneModel.js` is the pure workspace model. A
workspace contains a binary `layout` tree, a map of pane records, a focused pane,
a presentation mode (`single` or `panes`), and the single-screen slot. Each pane
owns its visible tab order, `activeTabKey`, and a most-recent-first
`recentTabKeys` permutation used when its active tab closes or moves away; tab
identity and navigation mapping remain in `tabModel.js`. The model normalizes
persisted input, seeds older blobs from the former neighbour-close order,
enforces unique tabs across panes, bounds pane count/depth, collapses empty
splits, and returns the same reference for no-op transitions.

`useWorkspaceSession.js` is the live state owner. It composes reducer transitions
through a synchronous ref boundary, persists the sole versioned
`mobius-workspace` local value, owns focused-pane presentation, and projects
content geometry. The durable snapshot restores the focused tab, pane layout,
and Standard/Builder world after a fully closed PWA is relaunched. A missing or
invalid workspace value fails closed to a fresh empty workspace; retained
active-destination keys can then restore the current chat or app through the
normal navigation path. There is no parallel flat-tab persistence format.

A project is a Möbius of its own, not a tab or the single-screen slot. While
`workspace.project` names it, `paintedWorkspace` presents it as the one screen
over whichever world is beneath, so no two projects, or a project and another
item, are ever side by side; `OPEN_PROJECT` with a null id leaves it and shows
that world unchanged. Every change is made to the workspace itself, never to its
painted form. A project's chats open only inside it: every way to open a chat
asks `showInProjectRef` first (`useNavigation.js`), a chat that joins a project
while open here moves there, and the drawer lists none of them. An app's source
(`app-source:<id>`) and a project's result remain ordinary tabs.

The render path walks the projected leaves. Each visible chat pane owns its own
retained `ChatView` surface and scroll controller. App frames remain in the
global stable-id cache, so moving focus or resizing a pane does not reparent or
reload an iframe. The global cache cap still applies across visible and retained
apps.

A surface that shows something else (an app opened from a chat, a project) keeps
the last chat it painted mounted behind it, hidden and without a stream
(`parkedChatOwners`), so Back shows that chat in its first frame instead of
rebuilding it. There is at most one per surface; it goes when another chat is
painted there, its Builder tab closes, or the chat is deleted. A `ChatView`
returning from hidden opens its saved window before that first paint, and the
activation read reconciles beneath it as for any reopened chat. A chat that
goes off screen closes its panels, options menu, helper preview and picture: a
modal panel left open there would keep the header and the drawer inert.

A kept chat is hidden with `content-visibility: hidden` and an empty clip, and
the page behind the open drawer is kept out of reach by the drawer's scrim,
`aria-hidden` and `useKeyboardBarrier`. A transcript still finding its place has
the clip, `aria-hidden` and the barrier, because it must keep its layout. None
of them is a property its elements inherit (`visibility`, `pointer-events`,
`user-select`, `inert`): toggling one of those on the page or a transcript
restyles every element of every open chat in the first frame of the very gesture
it serves. The barrier sets `inert` only once a key reaches for them (Tab,
Select all, find); find opened from the browser's own menu sends no key, so it
still finds text behind the drawer or a dialog. The browser skips the contents
of a chat hidden this way, so observers in it report everything as out of view:
code that acts on such a report ignores it while `ChatSurfaceHiddenContext` is
true and measures again on return (`useViewReports`, `useOffscreenNudge`).

A gesture must not cost more as the chat grows. A dialog (`useDialogFocus`)
therefore blocks what it covers the way the drawer does, and makes inert only
what it leaves in view. Two kinds of style rule break this from anywhere in the
stylesheet, because the browser applies them to every element under the parent
of whatever was added or removed: a sibling rule whose left side names no class
(`li + li`, `:not(.x) + .y`; write `li:not(:first-child)` or name it), and
`:has()` on an ancestor of something each message has, or on one whose rule ends
in no name (`.card:has(> .action) > *`; give the card a class).
`gestureGrowth.test.js` compares a short chat with a long one.

A chat open in both Standard and Builder has a `ChatView` mounted in each, and
the hidden one is not updated. On a switch the copy leaving hands over what only
it knows (its live frame, running state and queue) in layout cleanups, and the
copy arriving takes that and the cached runtime in layout effects of the same
commit, so its first painted frame is current. The activation read still follows
and stays the authority: Stop and Steer keep their place but do nothing until it
settles.

### Placement and interaction

`workspacePlacement.js` is the policy seam. Producers issue semantic requests
such as `placement: 'beside-source'`, `activation: 'background'`, or the internal
`live-preview` activation. `resolveWorkspaceRequests` combines those requests
with the current model and device projection. App-build previews therefore use
the same path whether they arrive live or are reconstructed after reconnect.
A live preview never gives keyboard or Back ownership to the preview, nor does
it replace the active tab in the pane that owns that focus. A missing app opens
in a safe companion pane, an app already in an unfocused companion switches
there, and an app parked beside the focused chat moves out before it is
revealed. When Standard is showing the building chat, entering Builder may
retarget `focusedPaneId` to the pane that owns that same chat; this preserves
the focused content rather than focusing the preview. When no companion is
feasible, the app stays parked rather than interrupting the focused surface.

Tab drag/drop, edge splitting, divider resizing, maximized-pane presentation,
Builder/Standard mode changes, and undo all dispatch through the workspace
owner. Feasibility is shared: at most four panes, depth at most two, and minimum
projected dimensions of 280×200. Phone mode admits only top/bottom split intent
and may project fewer leaves without discarding the underlying tree.

### Navigation and lifecycle constraints

1. **Do not remount ChatView to re-measure.** Each pane owns its scroll geometry;
   resizing updates that owner while preserving follow-bottom and the current
   reading anchor.
2. **Do not reparent keyed app iframes.** Visible app panes count against the
   global app cache. Stable render ownership avoids reloads and initialization
   timeouts.
3. **App ids remain numeric at the navigation boundary.** Every open flows
   through `tabModel.tabNavTarget`; string/number divergence can double-mount an
   app frame.
4. **History entries carry pane ownership.** `useNavigation.js` tags shell
   entries with the restorable route and pane hint, and repairs that hint when
   focus or tab ownership changes. Back/Forward must not infer a pane from
   visual order.
5. **Single and Builder are two projections of one durable workspace.** Mode
   transitions capture presentation state but never maintain a second layout
   model. The single-screen slot is explicit, including an intentional null New
   Chat destination.
6. **Test behavior at the owner boundary.** Pure model tests cover invariants and
   reference stability; hook tests cover same-batch transition composition;
   browser tests cover resize, drag, navigation, and scroll continuity.

The central extension seam is semantic placement plus pure model operations.
New workspace features should add an owned transition or projection rather than
mutating pane-shaped state in `Shell.jsx`.

## Navigation back-stack + drawer model

On narrow layouts the drawer is modeled as a *virtual route*: opening it pushes one history entry but keeps the URL at `/` (`openDrawer` → `pushNavEntry('drawer')` + `drawerPushedRef = true`). On desktop, navigation is instead a persistent sidebar whose open preference belongs to `Shell`/`useDesktopSidebar`; it never reads or mutates the mobile sentinel. `Shell` derives the rendered navigation from those independent states. When a viewport widens while the mobile drawer is open, it keeps the modal interaction boundary in place until `closeDrawer()` has consumed the sentinel, then exposes the saved desktop preference. Untagged iframe-created entries encountered during that close are traversed serially before the desktop sidebar becomes interactive.

The mobile design satisfies a few hard desiderata — no "two drawers" artifact during Chrome-Android swipe-back, the 250ms slide stays visible, one back-press exits the PWA from home, and closing the drawer (overlay tap / X) must never navigate. Three load-bearing invariants in `useNavigation.js` enforce this: (1) **`navTo` consumes the existing drawer-sentinel rather than pushing** when the drawer is open (it pushes one `'nav'` entry only if the drawer was closed), so an in-app nav reuses the drawer's history slot instead of growing the stack — keeping history pinned to a pre-drawer snapshot and killing the BFCache artifact; (2) **every close path funnels through `history.back()` → `handleBack`**, whose drawer-first guard (`if (drawerOpenRef && drawerPushedRef) { close; return }`) prevents over-popping `navStackRef`; (3) **`drawerPushedRef` is a ref, not state** (mutated synchronously in the same task as the history call) and is the single source of truth for "is a drawer-sentinel above the current entry." Activating the already-current destination is a close/no-op and must not create a duplicate history edge. Every shell-pushed entry is tagged `{__mobiusNav:true, kind}` via `navHistory.js` and written to *both* the classic History store and the Navigation API entry (`updateCurrentEntry`); both back handlers ignore untagged pops so sandboxed-iframe phantom entries can't over-pop — do not drop the tag from any push site or genuine sentinels read as phantoms and back-nav dies. Mini-apps install their own back-targets via the `moebius:nav-push` postMessage protocol (per-app counts in `appSentinelCountsRef`, capped at 20), consumed before navStack pops; `Shell.deleteChat` must scrub `navStackRef` of the deleted chat's entries or back lands on a 404'd chat. Three architectures were tried and rejected (per-nav pushState, `flushSync`-before-pushState, perpetual single-sentinel) — read `tests/navigation.spec.mjs` before changing anything.

Ordinary reloads preserve a matching tagged chat/app route and its shell index,
rather than reclassifying the current entry as a new base. A base entry that
shows a non-chat surface is still replaced and gets the HOME seed behind it, so
Back after reload reaches chat instead of leaving Möbius. Each shell push marks
its tagged source with `hasShellForward`, so even a popstate-only browser can
recover the Forward edge after reload without a second persisted history stack.
Where available, the Navigation API's next entry verifies that Forward remains
inside shell-owned history. Explicit launch destinations still establish their
own base; a fresh push discards the previous Forward branch.

New Chat's provisional row ownership outlives its visible presentation. Leaving
releases the keyboard lease, not the creation session: Back/Forward must restore
its composer without reading a not-yet-created row as a deletion. An off-screen
allocation may publish success or failure but never redirect the workspace;
an off-screen id conflict is remembered and applies the same silent rotation
when its chat is visible again. A queued first Send waits for that chat to be
materialized, visible, and runtime-ready; handing it over retires the creation
session. Consuming
its durable handoff is a one-shot claim shared by retained/remounted views, not
merely a component-local request token.

Transient shell surfaces that should dismiss on browser Back use the same owner
through `useHistoryDismiss`. Opening one pushes a tagged `kind:'dismissible'`
entry before the surface paints. An explicit close (X, backdrop, Escape)
dismisses the surface SYNCHRONOUSLY and consumes that entry with
`history.back()` as bookkeeping — it must never wait for the traversal, because
a wedged WebKit Navigation store (iOS 18.4+, `navHistory.mirrorCurrentEntry`)
can deliver it untagged or not at all, which left the chat image viewer open
with a permanently dead close button. A browser Back/swipe instead reaches the
registered dismissal through `handleBack`; both navigation-event paths
recognize a `dismissible` source BEFORE their phantom guard and before the
Navigation API's `canIntercept` gate, and neither pops `navStackRef`. Each
registration captures the tagged shell cursor it was pushed from, so an
untagged iframe landing restores that cursor rather than leaving it pointed at
the consumed sentinel. Explicit-close traversals are also correlated with the
entry that issued them: if delayed bookkeeping crosses a newer surface's
sentinel, it never dismisses that surface and the navigation owner re-arms the
same logical sentinel at the committed cursor. Forward traversal deliberately leaves a
dismissed transient closed and treats its physical entry as a no-op sentinel;
reopening it pushes a fresh entry and naturally truncates that stale Forward
branch. Do not add component-local `popstate` listeners for these surfaces —
they race the shell's indexed cursor and break Safari's source-state fallback.

## Service worker + offline

Möbius uses one root-scoped service worker, `frontend/src/sw.js`, to keep shell and mini-app navigations same-origin when offline. The shell route is the Workbox app-shell path: `NavigationRoute(createHandlerBoundToURL('/index.html'))` serves the precached shell, with `/apps/`, `/app-assets/`, `/app-embeds/`, `/shell/embed`, `/sites`, and selected published-style paths denied so backend-owned documents don't become the SPA by accident. Mini-app code is split from that shell path: `/api/apps/{id}/frame` and `/api/apps/{id}/module` match `isAppCodeRoute()` and go through `appCodeHandler(OFFLINE_APPS_CACHE, { gated: false })` — frame/module caching is deliberately NOT gated by `offline_capable`. Standalone `/apps/<slug>/` navigations use the same handler with `gated: true`: only a `200` carrying `X-Mobius-Offline: 1` is stored; a headerless `200` purges the standalone entry. The server sets that header for `offline_capable` apps in `routes/app_runtime.py:get_frame`/`get_module` and `routes/standalone.py:standalone_shell`.

`appCodeHandler()` normalizes the cache key by stripping `token`/`_`/`install` but KEEPING `v`; freshness rides `?v=<app.frame_version>` becoming a new key, not a connectivity probe. Once a versioned entry exists, `shouldServeCacheFirst()` serves it immediately while `event.waitUntil()` refreshes in the background. Cold paths and refreshes use `cache: 'reload'` through `boundedFetch()` so browser HTTP-cache revalidation can't hand the SW a bodyless `304` (`NET_TIMEOUT_MS` is a 3000ms hang guard, not a latency knob). `appCodeStoreAction()` is the storage policy: ungated frame/module stores every `200`, gated standalone stores only `X-Mobius-Offline: 1`, all non-`200` ignored; `applyAppCodeStore()` tolerates quota failures and deletes superseded same-route entries with a different `v`.

Packaged static documents use a separate rule. `/app-embeds/` entry documents
retain their own response-sandboxed cache key. A response-sandboxed opaque child
is not controlled by the shell worker, so its relative JS/CSS/media requests use
normal network/HTTP caching and have no packaged-static offline guarantee. Only
an actual SW-controlled subresource request may normalize to the ordinary
`/app-assets/by-id/…` identity; fetch/XHR and document requests retain the embed
namespace, preventing a sandboxed entry response from aliasing onto the ordinary
protected lane. No recursive crawler is implied: a future offline-capable package
needs an explicit manifest/static-assets warm contract. The controlled-page
regression pins the cached entry as packaged content rather than shell HTML.

Install-time precache includes the Vite shell plus the D3/Pixi classic scripts Memory loads by URL. Package imports are already inside each compiled app artifact and must not be duplicated in the shell precache. Runtime `/vendor/` remains `CacheFirst` for explicit public assets. `setCatchHandler()` returns precached `index.html` outside `/apps/` and `offline.html` for standalone/app-asset failures, avoiding native offline chrome. Two anti-patterns: do NOT reintroduce a `mobius-shell-nav` HTML cache (navigations bind to the precached `index.html` so HTML and hashed bundles advance together), and do NOT gate in-shell frame/module reads on `offline_capable` (that flag gates standalone offline opens, while in-shell code warm-up and storage behavior are universal). There is no hand-edited `VERSION` constant: `activate` deletes stale runtime caches via `isStaleRuntimeCache`, and Workbox handles content-versioned precache cleanup separately.

Shell rebuilds never own document navigation. `shell_rebuilt`, agent-authored
`shell_apply_now`, and resume-time worker discovery collapse into one
`updateAvailable` bit in `useShellUpdateController`; ordinary chat/app navigation
does not read or mutate that state. The shell offers one explicit **Update now**
action, and only that owner action performs the controlled worker handoff and hard
navigation. A newly opened online document is already fresh because shell navigation
is network-first; a warm document that missed a transient event discovers the waiting
generation on a later foreground boundary and advertises it without interrupting work.

Before the explicit navigation, `flushPersistedQueryCache()` writes the current
allowlisted cache directly, so the reloaded ChatView hydrates the latest assistant
row rather than a previous partial while its authoritative GET revalidates, unless
the write misses the deadline below. Both this write and the throttled one use
`shouldPersistQuery`, which skips a query still on its first fetch: TanStack would
dehydrate its in-flight Promise, IndexedDB cannot clone that, and one such entry
would fail the whole write. Both go through `lib/queryCacheStore.js`, which keeps one
IndexedDB record per query and, in one transaction, writes only those that changed.
A sign-out erases them and counts itself in that transaction. A page that began its
restore before it writes nothing more, so a tab left open cannot bring the erased chats
back. One that begins later finds no saved chats.
The wait is bounded by `awaitCacheFlushBeforeReload()`: IndexedDB can be
blocked by another browser lifecycle transaction, and a best-effort cache write must
never strand an owner-requested refresh. The write may still finish after the deadline.

## Mini-app manifest (mobius.json)

Every mini-app ships a `mobius.json`; the dependency-free source of truth is `backend/app/manifest_contract.py`, used by Store install, explicit local apply, and `backend/scripts/validate-app.py`. Five required non-empty string fields are `id`, `name`, `version`, `description`, and `entry`; `entry` must be the canonical `index.jsx` used by the source/apply lifecycle. The `id` is the package's current slug request (source dir `/data/apps/<slug>/`; `allocate_unique_slug` can diverge it on a collision, and cron registration keys off the resolved `app.slug`), so it uses charset `a-z 0-9 - _`, cannot start with `-`/`_`, and cannot be purely numeric (bare integers are reserved for the numeric-id storage tree).

Published apps should generate one random UUID once and declare it as `package_id` (for example `urn:uuid:550e8400-e29b-41d4-a716-446655440000`). It remains unchanged across product, manifest-id, repository-path, and owner renames. GitHub-backed packages are additionally bound to GitHub's immutable numeric repository identity, so a repository rename or transfer only changes the fetch locator. Moving code into a different repository is an explicit trust transfer: the old trusted manifest declares the same `package_id` plus `moved_to: {"manifest_url": "https://.../mobius.json"}`. Existing installs accept the new repository only after fetching and verifying that declaration from their current source; a separate fork generates a new package id. A reviewed service uses its own stable `service.id`, independent of both the package's current `id` and installed slug. Manifests that declare both `package_id` and `service` must declare `service.id` explicitly.

**Update discovery.** `GET /api/apps/{id}/update-check` and `GET /api/apps/{id}/update-candidate-preview` fetch the candidate Git commit (optionally from a catalog `manifest_url`) and resolve it to an installed row with the installer's own rule, `install.resolve_package_row`: permanent `package_id`, then the stored or ref-independent address, then a `previous_manifest_url` whose resolved GitHub repository id equals the candidate's (an unresolved identity, as on a legacy row, proves nothing), then a `previous_id` rename. The install preview uses the same rule. A candidate is offered only when that rule names this app, so discovery never offers an update that install would refuse or apply to a different row. When it doesn't, `update-check` returns `update_available: null` with `candidate_rejected: {code, message}`, and the preview answers 409 with the same object as `detail`. Discovery reads a candidate only from the app's own Git origin: a catalog `manifest_url` in another repository (a moved or renamed repository, or another owner's) is not fetched and is reported as `repository_moved`. Reinstalling from the Store follows such a move when the new repository proves it is the same app (a same-owner `previous_id` rename, or matching GitHub repository ids for a permanent package); otherwise it adds a separate app. A candidate in the app's own repository that the rule does not name as this app is `identity_mismatch`. Clients should treat unknown codes the same way. Every other unknown (no Git source, a failed fetch, an unreadable package) keeps `candidate_rejected: null`.

Optional fields the parser recognizes include `package_id`, `moved_to`, `previous_id`, `icon`, colors/display, `offline_capable`, `embeds_agent`, `agent_role`, `offline`, `permissions`, `storage_seeds`, `static_assets`, `source_files`, `skills`, `system_prompt`, `schedule`, `agent_activities`, and `shell_shortcuts` (`false` stops the app frame capturing the shell's keyboard shortcuts, for apps such as editors that need those chords). `previous_id` and `previous_manifest_url` remain bounded migration aids for installs that predate permanent package identities; they are not the steady-state identity model. Decorative-only fields such as `author` and `homepage` are not validated or stored. `license` is not stored either, but Store publication requires it to be one of the free licenses the Store offers (`store_licenses.OFFERED_LICENSES`), with its text in a root license file (normally `LICENSE`). An app the Store already lists may instead keep another free license it declares (`store_licenses.LISTED_FREE_SPDX`); the Host admits that update only when the listed revision declares the same one. Three gotchas: (1) **`runtime` (`imports`/`esm_deps`) is informational**; dependency resolution is governed by the pinned self-contained compiler in `app_compile_contract.py`. (2) **`storage_seeds` value type is a switch**: a string is a repo-relative file the installer fetches; a non-string is stored inline as JSON. (3) **`schedule.job` has dual semantics** — with an exactly five-field `schedule.default` it installs recurring cron; without it the script is an on-demand build hook. In either mode the script declares its interpreter with an absolute shebang; the platform never guesses from its filename or executable bit. Logical `static_assets` destination `x` is materialized at source path `static/x`. One 64 MiB `PACKAGE_MAX_BYTES` bounds every file a package declares (entry, icon, job, source files, static assets and file seeds), summed per declaration because each is written separately (`manifest_contract.package_bytes`): HTTP and Git installs charge that sum, local apply and `validate-app.py` check it from file sizes, and Store publication bounds both it and its whole tree, so every published app is installable. Beyond the 64 KiB manifest cap and the skill and system-prompt caps that bound agent context, no declared file or file kind has its own size or count cap; Store publication also limits a release to 250 files. The compile contract refuses a compiled module larger than the 8 MiB the shell loads, so large data belongs in `static_assets`, fetched at runtime.

`agent_activities` is the app-neutral presentation contract for scripts an app
asks the chat agent to run. Each activity declares an id, a repo-relative
`entry` also present in `source_files`, its exact positional `arguments` count,
and a short `running_label`. The platform binds the command path to the
installed app identity, accepts only one simple direct/Python/`bash -lc`
invocation, and persists a bounded lifecycle marker on that ordinary tool
block. A completed script prints a final
`MOBIUS_APP_ACTIVITY_V1:{...}` JSON line with the same `activity_id`, a
`succeeded|empty|failed` status, required `label`, and optional `detail`,
`warning`, resources (`label`, optional `summary` and own-app `intent`), and
`operation_key`. Receipts from one app sharing an `operation_key` are the pages
of one operation; the chat renders them as one row at render time only
(`foldAppActivityOperations`), so stored blocks and cold-transcript preparation
keep every page. The shell owns identity, bounds, persistence, safe own-app
navigation, and the generic card; every domain concept and all additional
protocol fields stay in the app. The declaration is not included in the
capability contract and grants no data, network, or execution permission. Old
Memory V1/V2 receipts remain a read-only transcript compatibility path, never a
live provider interface.

## Testing — determinism principle

Flaky e2e is a SYMPTOM of app non-determinism, not slow tests. Fix at the source:
(1) eliminate app races — the SW first-install reload (only reload on a genuine
update), and make the SSE stream (event) authoritative over the reconcile poll so
optimistic state is never clobbered mid-turn; (2) mock the clock for genuinely
time-dependent behavior; (3) wait on signals/state, never `setTimeout` durations;
(4) expose a "settled" flag from the app rather than guessing a delay. The two app
fixes above took `handleStop` 0→3/3 and removed the steer/app-canvas deterministic
failures — product improvements, not test hacks.

`backend/memeval/` is the offline evaluation harness for the memory system —
synthetic/real-session corpora (`corpus.py`, `fixtures/`) run through
consolidation and recall metrics (`runner.py`, `systems.py`, `metrics.py`),
including a reflection-in-the-middle stage (`reflection_stage.py`). It is dev
tooling, never imported by the running app; `backend/tests/test_memeval_*.py`
cover it deterministically.

## See also

- **Build / test / run commands and the dev loop:** `CONTRIBUTING.md`. (The #1 deploy gotcha — a stale `/data/platform/frontend/dist` masking a fresh image — is covered under *Frontend serving priority* above.)
- **Subsystem deep-dives are inlined above** as their own sections: *Stop-chat contract*, *AskUserQuestion interception*, *Chat persistence — single-writer actor*, *Navigation back-stack + drawer model*, *Service worker + offline*, and *Mini-app manifest (mobius.json)*. (The chat-persistence v2 design + staged-rollout notes remain internal/gitignored — the as-built contract is the section above.)

### Trusted shared-browser access

Connect manages per-recipient access to this instance, not screen mirroring or
isolated accounts. `browser_access.py` owns grants (until explicitly revoked)
and hashed renewal sessions (30-day idle window). Owners share by inviting a
mobius.you handle: account grants pin a verified issuer and subject. The feature
requires the configured HTTPS origin.

Link invitations (`kind="invitation"`: an owner-labelled grant plus a hashed,
one-use, one-day link) are retired: nothing creates, re-issues or redeems
them, so a link still unused when an installation upgrades stops working.
Existing link grants still list, keep the sessions they already opened and
revoke like account grants. Recipients are re-invited by handle.

`routes/browser_access.py` owns grant listing, account invitations, revocation
and the same-origin cookie exchange. A 15-minute bearer stays in memory; the
renewal credential is HttpOnly/Secure/SameSite=Strict and path-confined to the
session routes. Signing in atomically retires the previous session presented by
its cookie.
Only a sign-in (account finalization) writes that cookie,
with a long fixed lifetime; renewal returns a bearer and never rewrites it, so a
late renewal response cannot overwrite a newer sign-in. The server-side idle
expiry is the authority. When two tabs sign this browser in, the last one wins
and the other tab notices at its next renewal. Independent browsers may hold
separate sessions.
This never replaces the installation owner's login. `/shell/shared` owns an
independent query cache and grant/tab-scoped navigation and drafts. Leaving ends
that browser session, while revoking the recipient ends all their sessions.

Every bearer descendant retains one `BrowserLineage`: the `browser_grant`, and
for browser-derived app, embedded-chat and media tokens also the originating
session. `browser_access.is_live` is the single rule every resolver, stream,
writer admission, delegation, app service and Connect replay uses; it checks the
live grant/session rather than trusting JWT expiry. Revocation is terminal
(nothing clears `revoked_at`), so the grant id alone is sufficient lineage.
Guest-started agent runs and child delegations retain durable grant lineage;
renewing or resuming work cannot manufacture installation-owner authority.
Turn-issued MCP broker capabilities also carry owner/grant lineage; upload and
response streams stop forwarding after their authority is revoked. Guest event
streams and broker exchanges share `access_signal.until_revoked`: committed
writes to access tables advance one in-process revision, and an open stream
rechecks liveness in a worker thread only when it moves (or after a 30-second
safety interval for out-of-process writes), so idle streams close on revocation
and busy ones cost no query per event. Bytes already
forwarded to a remote service cannot be recalled.
Installation identity, credential, access administration and lifecycle controls
remain separately gated; ordinary readable owner-input cards retain their
existing participant-answer contract. The owner's Möbius account (profile,
sign-in email, deployments and credit), management of the owner's GitHub
connection, and publishing or changing anything on GitHub or the Community
Store under the owner's identity (Contribute's sends, updates, assignments,
merges and replies, project pushes, Store listings, reviews
and install receipts) are refused to any bearer carrying a guest's lineage:
the guest's session and the apps, services, agents and helpers it starts,
whatever access the guest holds (`deps.require_account_owner`,
`require_account_owner_control`). The owner's phone location history (all
`/api/location` routes, including an app's `location_history_read`) is refused
to that lineage the same way (`deps.get_location_owner` for writes,
`get_owner_or_app_with_location_history_read` for reads). The apps a guest uses
may still read GitHub through the owner's connection, as part of the shared
workspace, and resolve handles in the public directory. This is an API
boundary, not a sandbox around what a guest-started agent or a guest-edited app
can later do.

The owner may turn on **Full access** for one account grant (`full_access`,
off by default; a one-time link is a bare cookie and never holds it). It lifts
exactly one gate, `require_owner_or_full_access_control`, for that grant's
lineage while `browser_access.has_full_access` holds; it is read on every
check, so turning it off or revoking applies to the next request, including
work the guest already started. It is a deliberate subset of what a connected
Möbius with Full access can do (that one holds the owner's own agent bearer):
deleting and recovering chats and projects, watching and stopping a chat's
compaction, setting an app's badge, deleting an uninstalled app, applying
reviewed app and platform updates, cancelling an update that was never
swapped in, restarting, and notification housekeeping. A delegated helper's
bearer never passes it. `require_installation_owner_control` itself never
admits a guest, so a route stays owner-only unless it opts in, and a test pins
the opted-in set. By rule, no opted-in route mints or uses a credential,
spends or chooses the owner's credit or provider, makes the owner's own
decision (app consent and permissions, runtime capabilities, payments,
settings), manages sharing or invites of any kind, subscribes to the owner's
notifications, forges the owner's records, or starts work under the owner's
lineage or creates anything else that would outlive the grant (jobs,
schedules, reminders, skills, resolver chats, hosted publications, paired
machines). Shared folders and screen control refuse every guest.

Revocation commits access denial first, then cancels attributed app-service
invocations, chat runs, queued input and Connect commands. Rejected queued input
keeps its content and identity. A remote stop is not claimed until confirmed:
202 means access is revoked but some work is still stopping. Cancellation state
survives Connect reconnection. This is trusted full workspace access, not a
hostile-tenant sandbox: it cannot undo copied data, completed writes, publication,
external actions or deliberate persistent machine changes. No screen relay,
private-network tunnel or automatic grant expiry is included in this version.

#### Account-linked shared access

`account_browser_access.py` owns a separate guest PKCE flow, never the owner's
runtime-enrollment receipt. Connect registers a local account grant with the
configured issuer using the existing managed broker or linked-account bearer.
The issuer derives the owner and origin from that credential, lists active
registrations in Shared with me, and issues one-use, identity-only proofs after
recipient sign-in and explicit consent. Directory entries are discovery, not
authorization. A lost registration response retries the reserved grant ID;
revocation or account replacement racing registration cannot activate it.

The callback verifies issuer, audience, subject, origin, grant, nonce and proof
expiry, then redirects with a non-secret pending ID. It never writes the refresh
cookie: a cross-site callback cannot receive the old SameSite=Strict cookie.
The shared shell removes the marker and finalizes with a same-origin POST. That
transaction consumes the browser-bound proof,
rechecks local permission, and retires the previous browser session. Failed proof
validation leaves that prior session unchanged. Verified proof admission expires
within 60 seconds; old pending rows are pruned on subsequent starts.

A recipient can leave without waiting for the owner. Shared with me carries a
`leave_url` for every share and invitation, to a confirmation page in the
sharing instance's shared shell. A sharing instance that predates leaving
shows a page that cannot complete it.
Its Leave button is a same-origin POST to `/session/account/leave/start`, so
a cross-site link alone ends nothing; that runs the same proof flow under a
separate pending cookie. The cookie that matches the callback state decides
its purpose, so a sign-in proof can never leave and a leave proof can never
sign in. A leave proof is spent in the callback itself, which runs the
owner's revoke and `end_grant`, including directory removal, so no
confirmation window can lapse. Declining an invitation is the same action.

Local validation pins the issuer, runtime origin and grantor credential generation
(or managed instance ID and owner subject). Changing those bindings invalidates
existing account-derived sessions and credentials; Connect lists such grants as
`inactive`, and inviting the same handle again replaces them. One live grant
exists per handle. Revoke and unlink share `browser_access.end_grant`. Unlink commits revocation of
all account grants before attempting descendant stops and issuer cleanup; partial
cleanup retains the link for an explicit retry. Legacy link-invitation grants
are not revoked by account unlink. Issuer-side link loss blocks discovery and new proofs;
it does not independently push revocation into an otherwise valid local session.

This protocol adds no new owner account and does not distribute owner passwords.
Deploy both issuer and runtime implementations before offering account sharing;
source-only tests do not activate the feature on a running installation.
