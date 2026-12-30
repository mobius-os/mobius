# Contributing to Möbius

Möbius is a single-owner, self-hosted PWA where the owner chats with an AI agent
(Claude Code or Codex, driven through its Agent SDK; the SDK runs the pinned CLI
binary as a subprocess) to build mini-apps and
edit the platform itself. The whole thing ships as one Docker container. This
guide gets a fresh clone to a running dev/test loop.

## Repo layout

| Path | What lives here |
|------|-----------------|
| `backend/app/` | FastAPI backend (app factory `main.py`, routers under `routes/`, SQLAlchemy models, chat/SSE plumbing). |
| `frontend/src/` | React 19 + Vite shell (chat UI, drawer, mini-app iframe canvas). |
| `skill/core.md` | The agent's system prompt (the "constitution"); read from the live checkout after restart, with an image-baked degraded-boot fallback. |
| `backend/scripts/seed-skills/` | Per-topic agent skills (building-apps, theming, cron, …), seeded into `/data/shared/skills/` create-if-absent on first boot. |
| `backend/app/bootstrap.py` | First-boot installation of the Store, Memory, and Reflection from their catalog repositories. Installed apps remain locally editable and updatable like every other catalog app. |
| `tests/` | Playwright end-to-end suite (repo root). |
| `backend/tests/` | pytest backend suite. |

`Dockerfile` builds the single image (frontend build + backend + pinned CLI
tools). `ARCHITECTURE.md` is the deep architecture reference — read it before
any non-trivial change.

### Deployment compatibility

Existing self-hosted and Railway installations keep their proven external
controller and topology across ordinary updates. A change to Compose, Railway
configuration, or the self-hosted helper is compatible reference source by
default; it affects new installations or a later intentional host refresh.

Before changing image or runtime behavior, review it against configurations
already installed in the field—not only the repository's current defaults. If
the release requires a new helper protocol or capability, mount, port, network,
privilege, secret-delivery mechanism, or Railway service setting, advance the
matching monotonic `deployment/*.required` marker. Advance it in the same
release as the matching monotonic compatibility revision in the fixed helper,
Compose, or Railway reference file. That retained paired edit is the bridge for
installations that skipped the marker-aware updater: their older classifier
already treats the legacy path as external work and will refuse an unsafe
in-product replacement. See `scripts/CONTAINER-REBUILD.md` for the exact bridge
files, marker table, and migration contract.

## Reviewed source conflicts in Contribute

Contribute normally proves that the exact published patch is already contained
in the installed source. A failed proof is not evidence that a broad local
feature stack is a prerequisite. First distinguish missing behavior from a
textual overlap caused by adapting the same fix to upstream.

Keep the automatic exact-tree guard unchanged. When a prepared patch needs an
explicit source review, its active source chat can use the existing private
`POST /api/github/contributions/{app_id}/{record_id}/source-continuity` operation.
This never pushes, publishes, changes the live source, or approves a restart.

There are two kinds of source review:

- **Later local refinement:** the captured source contained the exact patch,
  but subsequent committed changes overlapped it. Review the complete source
  advance and attest the existing continuity envelope.
- **Upstream adaptation:** the installed variant and reviewed patch overlap
  without ever being byte-identical. Call `app.app_git.preview_source_resolution`
  using the live source directory, recorded `base_sha`, `head_sha`,
  `diff_sha256`, and review checkout as `review_source_dir`. Pass the current
  committed live HEAD as `source_sha`, not an older captured source revision.
  This read-only preview runs its Git proof in a disposable repository. It
  returns `None` if there are no real conflicts or if any nonconflicting change
  is missing from the installed source. Otherwise its `conflict_paths`, full
  `diff` bytes, and `diff_sha256` describe the exact resolution to review.

Read every line of the published diff and the resolution diff, including all
local choices on conflicting paths. Verify the same behavior is retained, all
local-only changes remain local, and no private material is proposed publicly.
A matching digest is identity evidence, not a semantic review. Never submit a
resolution digest merely because Git reported a conflict. If the patch is
missing or the resolution changes intent, repair the source/review instead.
Record the resolution rationale and conflict paths in the private quality
review, then pin its `all_clear` verdict to the exact reviewed head.

The attestation body has these exact fields:

```json
{
  "base_sha": "reviewed base commit",
  "head_sha": "reviewed head commit",
  "source_sha": "captured source commit from the record",
  "diff_sha256": "canonical published diff digest",
  "reviewed_through_sha": "current clean installed source commit",
  "source_advance_diff_sha256": "canonical captured-to-current source diff digest",
  "review_identity_sha256": "current reviewed record envelope digest",
  "source_resolution_sha256": "preview resolution digest, for adaptation only"
}
```

Use `app.app_git.canonical_diff` for the complete source advance and
`app.github_contributions._reviewed_source_identity(record)` for the versioned
review envelope. For adaptation, the captured and current source may be the
same commit; the advance digest is then SHA-256 of empty bytes. Omit
`source_resolution_sha256` for ordinary later-refinement continuity.

The server independently checks the active source-chat authority, all-clear
record, exact branch/diff, clean current source, both review digests, and the
resolution. The immutable witness survives restart and exact retry but expires
on a source rewind or any later commit touching a reviewed path, including a
revert-and-reapply or a merge-parent change. Only a later, separately approved
Send converts it into publication provenance. Accepted upstream work still
uses the ordinary update/resolver path, preserving local resolved differences.

## The lifecycle writer of a Contribute app

`lifecycle_writer` is a key in the Contribute app's own `settings.json` (in its storage folder, beside
`contributions/`) that both the app and the platform's contribution routes read (`app.contribution_lifecycle.writer_mode`):
`"engine"` writes each record's `status` and `lifecycle` field from the shared lifecycle engine. Absent or anything
else (for the platform, which reads at most 64 KiB, also an unreadable or larger file) means `"shadow"`: records are
written exactly as before and the engine only logs where it would differ.

## Tests

The required PR checks live in `.github/workflows/test.yml`; the commands below mirror them.
A pull request runs only the suites its files can affect
(`scripts/ci-test-scope.sh`); the merge queue runs all of them. The browser
suite is not a pull request or merge queue check:
`.github/workflows/browser-tests.yml` runs it on `main` once a day and keeps one
issue open while it fails.
After protected merges, `.github/workflows/main-image.yml` publishes the
prebuilt `ghcr.io/mobius-os/mobius:main` Railway image without repeating the
test suite.

## Stable releases

`stable` is a protected branch that receives reviewed releases of `main`. A
release is a version tag on it. New installs follow Stable; a hosted one does
when mobius.you starts it from the Stable image
(`MOBIUS_NEW_INSTALL_CHANNEL=stable`). The owner chooses Latest or Stable in
Settings › Updates › Version.

1. Run **Actions** › **Release to Stable** on `main`. It takes the newest commit
   of `main` whose image passed its start test, runs the browser suite on it,
   and opens a pull request into `stable` from a branch such as
   `release/v1.2.3`. Leave the version empty for the next number. What you write
   under "For owners" is published at the top of the release. While a release is
   open, running it again updates that pull request. It refuses when `stable`
   has a change that `main` lacks, and when the open release's number has been
   released or tagged by hand meanwhile.
2. Add the pull request to the merge queue. **This is the approval: the version
   goes out to everyone on Stable once its image passed.** The queue tests the
   merged tree and adds it as a merge commit, so `stable` keeps the history of
   `main`. `main-image.yml`
   publishes the image of the commit that `stable` points at after the queue's
   update and records the digest that passed its launcher proof. It publishes
   only when every check that the rules of `stable` require passed in the
   queue's test run of that exact commit; jobs that are not required neither
   hold it back nor count. When the
   queue adds several pull requests in one update, only the last merge commit
   gets an image; the merge commits under it cannot be released by themselves.
   When one of those is a release, the run of the last commit fails and names
   the tag to push for it.
3. When the image passed, `main-image.yml` tags the merge with the version of its
   branch and starts `.github/workflows/stable-release.yml`, which checks
   the tag, waits for the image proof, records a draft release with
   `release.json` (version, commit and image digest), moves the `stable` and
   `v1.2.3` image tags to that digest, and publishes the release last.

To release only some changes, such as an urgent fix, make a branch from `stable`
by hand, start the Browser tests workflow on it and merge it the same way. A
branch that is not named `release/v1.2.3` releases nothing by itself: push the
tag for the commit that got the image, `git tag v1.2.3 <commit>` and
`git push origin v1.2.3`.

When `main` later changes the lines of such a fix again, Release to Stable stops
because Git cannot tell whether `main` still has it. Check that `main` has every
fix of `stable`: `git cherry -v origin/main origin/stable` marks the ones it
surely has with a minus; look at the others. Then make a branch from `stable`, run
`git merge -X theirs <commit>` on it with `main`'s newest commit of those fixes,
and merge it into `stable`. That releases nothing, and the next run works again.

The tag offers the version, not the merge. Tags are released in order, one
at a time. A tag that is not newer than every recorded release is refused. So
is a tag on a commit that got no image; a version tag cannot be moved, so tag
the built commit with the next version. The decisions are in
`scripts/stable-release.py`.

A rerun continues the release its draft names. The draft's notes carry the
version, commit and image from the request that creates it, so a rerun adds a
`release.json` whose upload was interrupted and promotes that same image. It
does not choose a build again. Only a draft that the workflow's own token
created (author `github-actions[bot]`) is continued; a draft from anyone else
is a conflict, whatever its notes say. After the version, commit and image, the
notes list the changes since the last published Stable release, cut to fit
GitHub's limit with a link to the full comparison; the first release names only
its commit.

The launcher proof of an image on `stable` first installs the last published
Stable release, the commit and image in its `release.json`, because that is
what owners on Stable run. Before the first Stable release it installs the
nearest earlier commit with a published image, as on `main`. It checks by
digest that it ran the recorded image of that release and the image its own
run published. Only an image publication that ran for `stable` proves a
release, so the commit `stable` was created from is not released by itself.
If another release is published after an image was proven, the release of that
image is refused until its image publication is rerun. The proof starts the
previous release from the digest in its `release.json`, not from its `sha-`
tag, so a later rebuild of that tag does not change what is tested. Still, do
not rerun the image publication of a commit that is already released: it
replaces the `sha-` tag with a build that was never released.

Two repository rules must exist before the first release: `stable` merges only
through a merge queue that uses merge commits, and `v*` tags cannot be moved or
deleted.

## Submitting a session branch

Install the repository's shared privacy and quality gates once after cloning,
and re-run the installer after pulling hook changes:

```bash
scripts/install-hooks.sh
```

The roots `docs`, `demo-logs`, `.claude`, `.pm`, `AGENTS.md`, and `CLAUDE.md`
are private workspace state. Keep them outside the public clone (local symlinks
are ignored), never force-add them, and never bypass a privacy hook failure.

Publish work through `scripts/submit-pr.sh` from the session worktree. It
refuses dirty, detached, `main`, or privacy-unsafe checkouts; rebases onto the
latest `origin/main`; updates the topic branch with lease protection; and opens
or reports its pull request. Required GitHub checks test the synthetic merge
before the PR can land.

```bash
scripts/submit-pr.sh
```

**Backend (pytest).** Hermetic Docker path (no local venv, tests current source
against the real image — Rolldown, Node, all deps):

```bash
docker compose -p mobius-test -f docker-compose.test.yml build   # image must exist first
docker compose -p mobius-test -f docker-compose.test.yml run --rm pytest
```

### Database changes

`Base.metadata.create_all()` creates missing tables but never adds a column to
an existing installation. Every new ORM column therefore needs a new,
append-only function in `backend/app/schema_migrations.py`; never edit a
function already registered in `_SCHEMA_MIGRATIONS`, because upgraded
installations have recorded that exact history and will not run it again.
Migration numbers strictly increase: after rebasing, renumber concurrent work
rather than creating two entries with the same numeric prefix. Declare indexes
and constraints on the model; schema SQLAlchemy cannot express (FTS tables,
triggers) goes in `backend/app/schema_baseline.py` for new databases, plus a
migration for existing ones.

Test both a fresh database and an upgrade from the upgrade floor.
`backend/tests/fixtures/schema_v0_0_4.sql` is a real new database of the floor
release with its ledger, deliberately frozen; never regenerate it from current
metadata, which would make a missing `ALTER TABLE` invisible. It changes only
when the floor is raised (COMPATIBILITY.md, "Raising the upgrade floor"). The
upgrade contract runs production's `create_all` → migrations order twice,
requires an idempotent ledger, and then requires `mapped_schema_gaps()` to be
empty; `test_schema_baseline.py` requires a new database to match the upgraded
one by meaning.

The history gate compares migration-owned code with the target branch itself:
published functions and their local helpers cannot change, and new versions
can only append. Only migrations whose IDs the target branch lists in
`FLOOR_MIGRATIONS` may be deleted, and that list only grows. New migrations
must also be self-contained; importing mutable runtime ``app`` modules makes
historical behavior drift with unrelated code. Before sharing any schema
change, run the dependency-free history gate against the branch you will
target and the fast contracts; before landing it, run the full backend suite:

```bash
python3 backend/scripts/check-schema-migrations.py --against origin/main
scripts/test.sh --fast
scripts/wt-pytest.sh backend/tests/test_db_migrations.py backend/tests/test_schema_baseline.py -q
```

A boot whose migrations fail or whose mapped tables/columns remain incomplete
deliberately starts no writer, reconciliation, scheduled work, or database
supervisors. It serves only the shell and bounded diagnostic/restart APIs with
`/api/ready` at 503. Recovery repairs the database externally; a clean restart
is then required to run the skipped startup phase as one coherent transition.

CI runs the equivalent natively: install `frontend/package-lock.json`, put its
locked `node_modules/.bin` on `PATH`, install the hashed
`backend/requirements.lock` plus `backend/requirements-static.txt`, run Ruff,
then run the platform suite with an 83% coverage floor. Recovery is a separate
service; this repository asserts that no recovery runtime or alternate boot
mode enters the Möbius image. Edit
`requirements.txt` as the human-readable input and regenerate the lock with:

```bash
cd backend
python -m pip install -r requirements-static.txt
python -m piptools compile --generate-hashes --strip-extras \
  --output-file requirements.lock requirements.txt
```

For one-off `docker run` probes, use `scripts/docker-probe.sh --timeout
SECONDS -- ...`. It gives the container an exact identity and removes it at
the daemon after a timeout, so killing the Docker client cannot leave a hidden
CPU- or disk-consuming probe behind. `scripts/docker-probe.sh --list` shows
the age, CPU, and memory of any active probes.

**Frontend unit (node:test).** From `frontend/`, after `npm ci`:

```bash
npm test           # = test:lib + test:hooks (two separate ESM loaders)
npm run lint       # correctness lint; legacy dependency-array findings warn
npm run test:coverage
```

The two scripts can't be merged: `test:lib` rewrites `import.meta.env`; `test:hooks`
aliases `react` to a hook-only shim (see `frontend/package.json` scripts).

Some of these tests mount components in Chromium through the repository root's
`@playwright/test`. Without that package or a Chromium they skip under a plain
`npm test` and fail in CI. They also fail under `scripts/wt-npm.sh` and the
pre-push hook once any checkout on the machine has the package. Run `npm ci` at
the root, then set `CHROME_BIN` or run `npx playwright install chromium` there.

Prefer behavioral assertions against the module that owns a transition.
Source-text assertions are reserved for generated artifacts, packaging,
security boundaries, and other build-time contracts that cannot execute as
ordinary unit behavior.

**Regression guards.** Treat a failing existing test as evidence about the
contract, not an obstacle to a green build. Before weakening or removing it,
determine whether it checks incidental implementation or an intentional
invariant. Preserve or generalize intentional guards when implementation
changes. A contribution that changes the contract must name the affected
invariant and justify the change; replacing a behavioral guard with a narrower
implementation-name check is not equivalent coverage.

Keep one canonical copy of each regression case. When consolidating tests,
compare their setup and assertions, not just their names. Give distinct Python
cases unique names: a later definition silently replaces an earlier one before
pytest can collect it.

**Chat scroll contract.** Before changing `ChatView`, read `ARCHITECTURE.md`
"Chat scroll + steer contract" and run the send/spacer browser specs. The first
visible user message always pins. A later direct, queued, promoted, or steered
message pins only when it was submitted at the one physical autoscroll tail;
reserved reply room remains part of that distance, so any upward reader escape
must keep the next send at the current reading position. Every pin returns to
hold until the user manually reaches the bottom again. Every visible user message gets a persistent reply-space
reservation, even after a short reply finishes or the chat remounts. Leaving or
returning always preserves the exact visible anchor and never restores
auto-scroll to a newer tail. New send and lifecycle paths must use the shared
state machine rather than deriving intent from geometry alone.

**End-to-end (Playwright).** The browser suite runs on `main` once a day. When a
change edits a browser test or could break one, start the Browser tests workflow
on its branch before merging. It runs only in `mobius-os/mobius`, not in a fork:

```bash
gh workflow run browser-tests.yml -R mobius-os/mobius --ref <branch>
```

For broad or risky work, select **Draft** in Contribute and use **Send PR** (or
**Update PR**). Contribute publishes the exact reviewed branch and opens or
updates a draft pull request; it does not merge anything. Let the hosted
pull-request checks run, then use **Request review** once they are green. To run
those checks, which include no browser test, on a branch already in your fork:

```bash
gh workflow run test.yml -R <your-login>/mobius --ref <branch>
```

Forks inherit every workflow file from upstream even though Contribute enables
only `test.yml`. Therefore `test.yml` is the sole fork-runnable workflow: every
job in every other workflow must carry
`if: github.repository == 'mobius-os/mobius'`. The focused hosted-check contract test
enforces this safe default. A future workflow may run in forks only through an
explicit allowlist change with corresponding review; never rely on missing
secrets, package permissions, or repository variables to fail after allocating
a runner.

Contribute has one GitHub permission contract: device flow always requests
public-repository and workflow access together. Do not add a second
limited-scope publication path or adapt reviewed commits onto stale fork bases;
sync a proven-behind fork when the Tests workflow needs its current default
branch, then push the exact reviewed commit. Existing partial credentials are
rejected before any GitHub write so the owner can reconnect once through the
same path.

Do not point raw Playwright, an auth setup, or a preview proxy at a live Möbius
backend. For a rare local reproduction, first commit the exact revision, then
run the host-only disposable wrapper from a Docker-capable host:

```bash
npm ci && npx playwright install --with-deps chrome chromium
scripts/playwright-local.sh --allow-local-e2e tests/navigation.spec.mjs
```

The wrapper clones that committed revision into temporary storage, builds a
separate backend/database/credential set on random ports, uses one browser
worker, and tears the stack down. It intentionally refuses uncommitted source
changes so the browser tests and served runtime cannot drift apart.

## Dev loop: explicit app apply

Edit the complete mini-app source tree under `/data/apps/<slug>/`, then run
`python3 /app/scripts/apply_app.py /data/apps/<slug>`. Apply snapshots one exact
Git tree, validates its manifest, compiles that tree, and publishes it as the
live app. A failed or partial draft leaves the previous live bundle unchanged.
There is no mini-app source watcher: saving files changes the draft, and apply
is the deliberate acceptance boundary. Editing the **shell** in the served platform clone
(`/data/platform/frontend/src`) IS live — `backend/app/frontend_watcher.py` runs
a debounced `vite build` into the served `dist/` (git operations fire no edit
events; `touch` a changed file to force a rebuild).

## Where to start

Read `ARCHITECTURE.md` first — it covers the backend/frontend module map, the
mini-app contract, the SSE streaming model, and the chat persistence actor. The
feature backlog lives in `.pm/` (a gitignored, local-only kanban: one markdown
file per feature with YAML frontmatter, viewed via `.pm/bin/pm board`); it is
intentionally not part of the public repo, so a fresh clone does not include
open work items.

## Code style

Python: 2-space indent, 80-char lines, Google-style docstrings. Comments are full
sentences (no Title Case, no enumerated steps). JS/JSX follows Vite defaults.
There is no enforced linter config in-repo — match surrounding code.

## Daily agent runtime proposals

`agent-runtime-updates.yml` checks stable releases daily at 05:23 UTC in
`mobius-os/mobius` only. It maintains one automation-owned PR, kept ready for
review: a draft proposal, including one a maintainer converts to draft by
hand, is marked ready on the next run. The runtime reviewers named in the
workflow are requested only when the branch changes or the PR was just marked
ready, and a failed request never stops the checks. It never merges, redeploys
an instance, or installs packages on an owner's volume. Keep required human
review, stale approval dismissal, required checks, and the merge queue enabled
on `main`.
GitHub must allow Actions to create pull requests. These are repository-owned
settings, not permissions the updater changes for itself.

The updater modifies existing declarations rather than adding a second runtime
manifest. Claude follows the SDK's bundled CLI (which can trail standalone
Claude releases). Codex's stable npm version selects the matching Git release's
immutable Python SDK commit and declared CLI package dependency. A missing
matching release or changed package contract fails visibly instead of mixing
versions. Only a changed Claude SDK pin regenerates the Python lock, retaining
unrelated pins where compatible.

The repository token cannot trigger PR checks through a bot-created PR, so the
proposal workflow explicitly dispatches the existing full `Tests` workflow on
the updated branch. A failed check/dispatch stays visible; there is no auto-merge
or separate, weaker acceptance suite. Review the diff and checks, then use the
ordinary protected merge process. Changes to this workflow need to reach the
default branch before its schedule exists.

Preview without changing or installing anything:

```bash
python3 scripts/update-agent-runtimes.py
python3 -m unittest discover -s scripts -p 'test_update_agent_runtimes.py'
```

Container replacement discards installations in the old container's writable
layer. The image already shares Claude's bundled executable and links Codex's
SDK package to its one CLI payload, removing the duplicate payload in the same
build layer. Persistent-volume custom installations are different: identify
exact obsolete copies and verify their replacements before approved cleanup.
Never treat an authentication/configuration directory as an installation cache.
