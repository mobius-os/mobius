# Building mini-apps

Advanced extension for Möbius mini-apps. Read it alongside
`building-apps-quickstart.md` and `visual-testing.md` when work needs packaging,
services/fetching, privileged storage, embedded agents, device capabilities,
immersive mode, navigation, changing Möbius's screens, or
app deletion/recovery.

This file contains only the advanced contract and deltas from the base
workflow. For an ordinary local create or straightforward update, the
quickstart plus visual-testing pair is complete.

Mini-apps are JSX components in sandboxed iframes. Each gets `appId` and an app-scoped `token`, and persists through `window.mobius.storage`. `AppCanvas`-mounted app frames intentionally omit `allow-same-origin`: their effective origin is opaque (`null`), they cannot read the shell's localStorage/owner JWT, and origin-bound browser stores such as IndexedDB/OPFS are unavailable. Root-relative API fetches still work when they present the scoped bearer; `window.mobius.storage` owns that transport and its offline fallbacks.

Standalone `/apps/<slug>/` launches render the same opaque app frame as the workspace; app-authored code never runs with the owner's credentials in either place.

## Choose the execution tier before wrapping

| Need | Use | Do not do |
|---|---|---|
| Normal JSX app using scoped storage/chat/fetch | Ordinary shell-mounted mini-app (opaque frame) | Add `allow-same-origin` or read owner storage |
| Existing packaged static game/tool nested by a wrapper | `/app-embeds/by-id/<appId>/…` entry document, response-sandboxed and heartbeat-gated | Frame `/app-assets/`, reveal on iframe `load`, or grant null-origin credentials |
| A separate backend service or an independent PWA | Ask for a platform integration; a separate service needs its own origin outside the mini-app | Nest `/services/<slug>` below the ordinary opaque app or fall back to the shell origin |

Opacity is a permission boundary, not a substitute for origin-bound browser
features.

---

## How this extends the base workflow

Keep the quickstart's product scope, visible-first sequence, explicit apply,
validation, and browser workflow. This extension changes only the mechanism
required by the advanced feature below. An installable app starts as a
root-level repository package and is installed from its raw `mobius.json` URL;
an ordinary local app stays on the quickstart path.

A Store-installed app is dormant until the owner accepts what it asks for in
one popup the first time they open it. Declare what the app needs in
`mobius.json` as before; neither you nor the app can approve it. The rows and
their wording are defined once by the platform (`CAPABILITIES.md`, "First-open
consent for Store apps").

### Accepting a local chat-history scope for an installed app

Editing and applying a Store-installed app's source never silently widens its
chat-history grant. After the partner explicitly approves the precise scope,
accept that one live permission separately:

```bash
mapi -X PATCH /api/apps/<app-id> \
  -H "Content-Type: application/json" \
  -d '{"chat_log_access":"summary_with_deleted"}'
```

Allowed values are `none`, `summary`, and `summary_with_deleted`; there is no
raw/`full` tier. The update preserves the rest of the Store-reviewed capability
contract instead of rebuilding or replacing it. Keep the same scope declared
in `mobius.json`, then verify the returned `chat_log_access`. This is an owner
permission action, not a substitute for applying the source revision.

With `summary` or higher, the app token reads `GET /api/chat-logs` (a
redacted, paged list) and `GET /api/chat-logs/<chat-id>` (one chat's
redacted messages). Each chat also carries its live state as the owner's
chat list shows it: `running`, `waiting` (durable automatic work such as a
Wait or a helper) and `open_requests`, a list of `{id, kind, revision}` for
the saved requests the chat has shown its owner and not yet settled
(`muted: true` when the owner muted it), plus a saved barring card of an
older release as `{id, kind: "question_card", revision: null}`. It is not
every prompt the owner can see: a secure-input card a running chat raises
live is not saved and never appears here, so an empty list does not prove
that no owner input is pending. A deleted chat always reads `running: false`,
`waiting: false` and `open_requests: []`. These are identities only: no
prompt, option, context, answer or secret label is returned. To refresh
known chats cheaply, pass up to 100 `ids` (`?ids=<a>&ids=<b>`) for one
unpaged answer; a named chat missing from it was deleted or is not readable.

Other privileged grants (`github_access`, `manage_apps`, and the rest listed in
`building-apps-quickstart.md`) have no such route: only a reviewed Store
install can hold them, and a local app's manifest value is ignored.

---

## Packaging / wrapping a pre-built or third-party web app

Sometimes the app you want isn't authored fresh in JSX — it's an existing built web app (a React/Vite/CRA/WebGL game, a tool's `dist/`) that you mount whole. The durable pattern is a thin Möbius wrapper (a small `index.jsx` around an iframe) plus a `mobius.json` that declares the build's own files as `static_assets`, so Möbius serves them under the app's asset route. Do **not** copy built app files into `/data/platform/frontend` or its `dist/`: that tree is the platform UI, so the app disappears on rebuild or, worse, `/some-app/index.html` falls through to the Möbius shell and opens Möbius inside Möbius.

Mechanics:

1. Clone the upstream third-party repo as input.
2. Make the app build as a static site with **relative** asset paths whenever the framework supports it (`PUBLIC_URL=.`, `homepage: "."`, Vite `base: "./"`, etc.).
3. Build into `build/` or `dist/`.
4. From the repo root, run:

```bash
node /app/scripts/package-static-app.mjs \
  --id cuberun \
  --name "CubeRun" \
  --version "1.0.0-mobius.1" \
  --description "Neon 3D runner game packaged for Mobius." \
  --homepage "https://github.com/<you>/<your-app>" \
  --build-dir build \
  --out-dir . \
  --icon icon.png
```

The packager writes `mobius.json` and an iframe `index.jsx`, enumerates every build file as `static_assets`, rewrites root-relative HTML/CSS asset references such as `/static/js/main.js` or `/fonts/foo.ttf` when the target exists inside the build, and fails on unresolved local CSS URLs. Once packaging succeeds it removes the imported repo's `node_modules`; failed packaging leaves dependencies in place so the build can be repaired and retried. Re-run with `npm install`, rebuild, and `--force` after later source edits. Verify the generated package before installing:

```bash
node /app/scripts/package-static-app.mjs --help
```

Install it through the app installer (no public repo or GitHub push), not by hand-copying into `/data`:

```bash
mapi -X POST /api/apps/install \
  -H "Content-Type: application/json" \
  -d '{"manifest_url":"<url-to-your-mobius.json>"}'
```

Runtime smoke checks for this class of app:

- `/app-embeds/by-id/<app-id>/index.html` returns the nested entry document with response CSP `sandbox` and no `allow-same-origin`.
- `/app-assets/by-id/<app-id>/static/...` and fonts/media return 200.
- Old ad-hoc routes such as `/cuberun/index.html` return 404, not the shell HTML.
- Opening `/shell/?app=<app-id>` shows the game/tool inside the nested iframe, not a copy of Möbius.
- **Visual smoke checks use the partner's viewport, even for standalone builds.**
  The authenticated helpers (`preview_app.sh`, `agent-screenshot.sh`) use
  `$VIEWPORT_WIDTH`/`$VIEWPORT_HEIGHT` for Möbius pages, but those values must
  be present in the shell environment; a raw
  `agent-browser open http://127.0.0.1:PORT/...` keeps whatever viewport the
  browser last had. Before any standalone/local-build screenshot or visual
  verdict, export a phone fallback and set the browser explicitly:

  ```bash
  export VIEWPORT_WIDTH="${VIEWPORT_WIDTH:-426}" VIEWPORT_HEIGHT="${VIEWPORT_HEIGHT:-860}"
  agent-browser set viewport "$VIEWPORT_WIDTH" "$VIEWPORT_HEIGHT"
  ```

  Only use a different viewport when the check is intentionally about desktop
  layout, and say so in the handoff. A wide screenshot of a phone-first app is
  a misleading verification artifact, even if the runtime smoke test passed.

### What to watch for

The wrapper is a thin Möbius app around someone else's build. The gotchas:

1. **Shape: a thin `index.jsx` wrapper around an iframe.** The wrapper mounts the build's entry HTML from `/app-embeds/by-id/${appId}/index.html` and stays small — branded loader/error state plus the iframe, nothing more. Never navigate a document through ordinary `/app-assets`: that lane remains clickjacking-protected and is not the nested-document boundary. The build's own files are declared in `mobius.json` `static_assets` as a map of *logical path → build file*. Set `offline_capable: false` unless EVERY asset the build pulls is warm/offline-safe.

2. **Relative asset paths are mandatory.** Build with a relative public base — CRA `homepage: "."` (`PUBLIC_URL=.`), Vite `base: './'`. Absolute references like `/static/js/main.js` 404 under the nested serve path (browser requests remain under `/app-embeds/by-id/<id>/`, not site root), so the build loads blank. The document never navigates the protected `/app-assets` lane. Because its effective origin is opaque, its own subresources are not controlled by the shell service worker and rely on network/browser HTTP caching; keep `offline_capable: false` unless the platform gains and the package uses an explicit manifest-driven warm contract. Rebuild with the relative base and re-check emitted HTML/CSS references.

3. **No external CDNs.** `/app-embeds` is stricter than an ordinary compiled mini-app: its script/style/font/connect/img/media/worker policy names only the enumerated self/data/blob sources and does **not** allow `esm.sh`. Package every runtime dependency, font, wasm/decoder, model and media file in `static_assets`. **Grep the build for `https://`** before mounting; disable unused CDN defaults rather than leaving a silent CSP failure. A packaged document cannot attach the wrapper's app bearer to `/api/proxy`, so do not treat that owner-authenticated route as a general asset fallback.

4. **Heartbeat, never `load` or a wrapper prefetch.** Mount the nested iframe immediately behind branded coverage. Its response sandbox makes the document origin `null`; a wrapper `fetch('/app-embeds/...')` is therefore a null-origin CORS request and duplicates the download. Keep the child hidden until an exact `event.source === iframe.contentWindow`, `event.origin === 'null'`, app-specific ready heartbeat sent after the child UI's first successful commit. Chromium fires iframe `load` for XFO/CSP/error documents too. On timeout, retain branded error/Retry UI; never reveal native browser error chrome.

5. **Theme the wrapper chrome.** The loader and error states use `var(--bg) / var(--surface) / var(--text) / var(--border) / var(--accent)` and `var(--font)`, and honor `prefers-reduced-motion` on any spinner — so the chrome tracks the owner's theme instead of clashing with the embedded build.

6. **Keep `static_assets` consistent, tracked, and exact.** Hashed filenames (`main.4f2a.js`) change on every rebuild, so a stale manifest is a broken app. After each rebuild, remove obsolete bundles, regenerate manifest paths, make sure every declared source is Git-tracked (ignored `build/static/` files do not ship merely because they exist locally), and reject undeclared build output. Prove the package from a clean clone.

7. **Null-origin subresources need scoped CORS.** The `/app-embeds/` lane intentionally returns `Access-Control-Allow-Origin: null` without credentials so fonts and JS `fetch`/XHR loaders for models, textures and audio work. Owner APIs still require a scoped bearer, so a packaged document cannot call them. Every response in the namespace—including SVG/XML/JS/CSS/media—keeps CSP `sandbox` so a browser-document-capable asset can never regain the Möbius origin when framed externally.

8. **Fix forward, no dead references.** If a build ships a feature you don't use that pulls an external/CSP-blocked resource (e.g. a compression decoder for an asset you actually ship uncompressed), disable that feature outright rather than leaving the dead CDN reference in place "just in case." A dead reference is either a silent CSP failure or future confusion; remove it.

9. **Mark invented business details as PLACEHOLDERS.** When localizing or rebranding a site (a garage, a shop, a clinic), any address, phone number, price, or testimonial you didn't get from the owner is fabricated — flag it as a placeholder the owner must replace (an inline `<!-- PLACEHOLDER: real address -->` plus a line in your handoff), don't present an invented address and phone number as finished contact facts. Made-up contact info reads as done and ships a lie.

(This is the technical packaging/wrapping pattern only. Mounting and serving the build inside this instance is the whole job — there is no public-repo publish step here.)

---

## Sharing a local app later

When the partner asks to share a local-first app as a repo, make the existing source tree installable instead of rebuilding it elsewhere:

1. Keep `mobius.json` at the repo root with stable `id`, `name`, `version`, `description`, `entry`, `icon`, complete `source_files`, any `static_assets`, permissions, and offline flags.
2. Keep runtime data, tokens, logs, generated reports, and local caches out of the repo; source plus declared static assets only.
3. Initialize git in the app source if needed: `git init -b main`, commit, push to GitHub, and keep the package at repo root on `main` or a tag. Root packages give the installer a real `origin` clone and clean PR-friendly diffs; repo subdirs and branch names with slashes fall back to synthetic upstream tracking.
4. Run `python3 /data/platform/backend/scripts/validate-app.py /data/apps/<name>` before push. It checks the declared source/import closure and bundles the real entry with the installer’s exact Rolldown contract, catching missing files, missing default exports, and production-only compile failures locally. Exit 3 (`INCONCLUSIVE`, or `build_stalled` from apply) means the machine was too busy to finish the build, not that the source is wrong: retry later instead of editing.
5. Smoke-install from the raw GitHub `mobius.json` URL on a clean instance or under a test slug before calling it shareable.

### Store listing — what the App Store shows before anyone installs

Publishing from the App Store's **Publish** tab makes the app's last applied
source public, and the Store refuses it without a listing. The listing is part
of the app's source, so it is reviewed, versioned and published with the code:

```json
"icon": "icon.png",
"store": {
  "tagline": "One line on what it does for the owner (at most 120 bytes).",
  "description": "Plain text: what it does, who it is for, what stays private (at most 4000 bytes).",
  "hero": "static/store/hero.png",
  "screenshots": [
    {"src": "static/store/main.png", "alt": "What the image shows, concretely.", "label": "Optional short caption"}
  ]
}
```

- `icon` and every listing image must be committed files; listing images live
  under `static/store/`. `hero` is optional; 1–5 screenshots are required,
  each with concrete `alt` text (at most 300 bytes) and an optional `label`
  (at most 120 bytes).
- Every listing image, the icon included, must be a real PNG, JPEG or WebP
  file of at most 6 MB, 8192 px on its longest side, and 32 million pixels in
  all (so 8192x8192 is too large; 5000x5000 fits). The file extension alone
  does not count. Images saved through the Store editor lose their EXIF,
  location and text metadata.
- Publishing makes the whole source public, so before it does, every
  committed PNG, JPEG and WebP (not only listing art) is checked for hidden
  metadata: EXIF and GPS, XMP, PNG text chunks, C2PA provenance, JPEG
  comments and thumbnails, and bytes after the image ends. The preview's
  `details` item names every such file. Clean one by re-saving its pixels,
  e.g. `python3 -c "from PIL import Image, ImageOps; im = ImageOps.exif_transpose(Image.open('f.jpg')); icc = im.info.get('icc_profile'); im.info.clear(); im.save('f.jpg', quality=95, icc_profile=icc)"`
  (turning it upright first, since the orientation tag goes with the rest,
  and keeping its colour profile;
  the same works for PNG and WebP without `quality`), or remove it if
  nothing uses it. A bare PNG `tIME` timestamp is allowed; any PNG text
  chunk is not, whatever its key (`Software`, `Author`, `Comment`, XMP...).
- Publishing requires a free license: `license` in `mobius.json` must be
  one the Store offers (`MIT`, `Apache-2.0` or `GPL-3.0-or-later`; the
  preview's `license_options`), with its full text in a root license file
  (normally `LICENSE`). An app the Store already lists under another
  free license may keep publishing updates under that same license. The
  choice is the owner's, made in the Store editor's license picker, so
  don't pick one for them. Never overwrite or
  delete license text that is already there: a remix must keep its
  upstream copyright notices.
- Publishing requires `store.category`, which places the app on a Store shelf.
  It is a category id from the Store's own list: lowercase letters, digits and
  hyphens, at most 40 characters (`productivity`, not `Productivity`). The
  choice is the owner's, made in the Store editor's category picker, so don't
  pick one for them; the editor treats any other value as no category.
- `store.keywords` is optional: a short list of words people may search for
  that the name, tagline and description don't use (`["todo"]` for a planner).
- Screenshots must be truthful and private: capture the app's real UI in an
  empty, demo, or fixture state, never the owner's own records, names,
  accounts, chats, or machines. Build a small demo state if the app has none.
- Apply the app so the listing is in its accepted source, then check it with
  `mapi "/api/community/publications/github/preview?app_id=<id>"`. Its
  `checklist` names every unmet item at once, and `ready` is true only when
  `listing` is exactly what the Store will publish. A `payments` item is about
  the owner's own payout setup, not the listing: leave it to them, and never
  remove an app's payments to clear it. With `ready` true, it only says that
  this couldn't be checked; publishing asks again. If a publish was cut off and
  payouts were refused since, the Store's Publish tab can look for the version
  on GitHub without sending anything.
- The owner can also write the listing by hand in the Store's Publish tab,
  which saves it into this same source. An older app with no `mobius.json`
  needs an agent to create one first, preserving its existing permissions,
  capabilities, and any schedule; a listing save will not guess that contract.
- Publishing itself stays the owner's action in the Store.
- Never rewrite or force-push the history of an app the Store already lists:
  every install updates only along that history, so a rewritten one stops
  all their updates. When a rewrite is genuinely required (leaked personal
  data or a secret), publish the next release declaring a history restart
  with a short, plain reason (`history_restart_reason`); the Store refuses an
  undeclared one (`release_history_restarted`), and each install then shows
  the owner that reason and lets them choose to update. Also delete the
  repository's old `mobius-release-*` branches that still hold the removed
  data, and treat a leaked secret as compromised: rotate it.

### What the Store's review checks

Every published version is reviewed by reading its code. A rejection names what
to fix, and each fix needs another release, so check these before publishing:

- **Promises match the code.** Compare every claim in the listing and on screen
  ("stays private", "nothing is sent", "works offline") with what the app does,
  its agents included. When personal data goes to an outside service people
  wouldn't expect, say which service and what it gets.
- **Outside content stays data.** Show names, messages, feeds and pasted or
  downloaded content as text, or clean it. Never build a command, query, file
  path or storage key from it unchecked.
- **Agents that read outside content alone are locked in.** Web pages, feeds,
  documents or messages that reach an agent in the background need a scope
  below `admin`, for the whole app or for that chat with `agent_access` (see
  "What the app's agents can reach"), and only the `allow_tools` they need:
  `web` or `keys` next to private data is a way out. Telling the agent to ignore
  instructions is not a boundary.
- **The reviewed code is the code that runs.** Use exact versions or commits for
  everything loaded or installed from outside Möbius, and no code whose purpose
  can't be read. For what Möbius provides, keep the bare imports and the
  unversioned `/vendor/katex/` path (see "Libraries").
- **No keys in the source, and no unused access.** Say in the listing when
  server code reads other apps, chats or Möbius itself.

After a rejection, fix every point of the note in one version, then look for the
same problem in the rest of the app. Make the change the note asks for rather
than a bigger one: new machinery is new code to review.

**Don't hand-bump a version constant in app source.** If an app carries its released version inline (e.g. `const APP_VERSION = '1.2.0'`), leave that line alone — the catalog/installer sets it per release, not your edits. Bumping it locally guarantees a merge conflict on the *next* update: your bump and the new release's bump land on the same line, so every update stops to ask the owner to reconcile a version number. Git already tracks your edits — you never need a version bump to record them. (This is the single most common avoidable update conflict.)

### Verify your own output — don't make the owner the test loop

Confirm the change works before handing control back, especially for a bug the owner already reported once: bouncing the same fix back unverified ("hit Build/preview and tell me if it works") is the failure mode, and it compounds when you claim "fixed" twice without ever checking. Drive the app yourself with the authenticated browser helpers in `visual-testing.md`. Where something is still out of reach (a real-device gesture, a push arriving on a phone), verify by the strongest available proxy and SAY which one you used and where it stopped: byte-check the served code (`curl` the compiled module / static asset and grep for the fix), walk the full dependency chain over HTTP (each import/asset returns 200, not the SPA HTML fallback), and curl the actual `/api/...` path end-to-end so a broken link or no-op handler shows up before the owner finds it. Name the verification ceiling you hit ("compiled module carries the fix and `/api/storage/...` round-trips; I can't test the long-press on a real phone, so confirm it on your device") instead of ending every turn by punting the test to the owner.

### Right-size the effort — check in before a big dig

A terse bug report ("fix the X app") is a request to *triage*, not a blank
check for a 10-minute, 40-tool-call rewrite. The verify discipline above
governs how you confirm a change you've *decided* to make; it is not license to
investigate exhaustively before you've even confirmed a bug exists. When a
one-line report doesn't reproduce immediately — the app loads fine, you can't
see the failure — surface your first finding and proposed direction and hand
back, rather than spelunking through source, sibling apps, the proxy, and logs
and then silently rewriting a data layer off three words. "I couldn't reproduce
a hang on a fast network, but this app polls one live service every few seconds
with no fallback, so a slow stretch would blank it — want me to make it compute
locally?" is one quick turn; the same fix arrived at through ten minutes of
unattended investigation and a full rewrite is exactly what the owner
experiences as "it took forever and did way too much." Match the depth of the
dig to the size and clarity of the ask: a vague or tiny prompt earns an early
check-in, not a maximal solo run. Propose before you build, for fixes too —
name what you found and the smallest fix that addresses it, then go, instead
of guessing big and over-working.

### Don't fabricate — clarify, then cite or hedge

When the owner asks you to "figure out something based on my preferences," ASK the clarifying questions and WAIT for the answers before producing a "tailored" result; never assert constraints they never gave (a cuisine, a budget, an occasion). For date-sensitive or live facts — fixtures, venues, standings, prices — fetch and cite (via `/api/proxy`) or hedge explicitly; when the facts aren't determined yet, give the structural answer and name the unknowns rather than inventing specifics that read as settled.

### Module hierarchy — split a growing app on concept boundaries

A trivial app is one `index.jsx`. As it grows, split on **concept boundaries,
not line count** — when a file is doing two unrelated jobs (you'd describe it
with an "and": "it holds the storage layer AND the globe AND the modal"), lift
each job into a sibling module. (~200 lines is only a smell that prompts the
look, never the trigger itself.) A clean hierarchy keeps each file small enough
to reason about and edit reliably.

Canonical layout for a complex app (a one-way dependency graph — nothing
imports `index.jsx`):

```text
/data/apps/<slug>/
  index.jsx        # the default-export App shell + composition ONLY (stays thin)
  storage.js       # the window.mobius.storage data layer: typed get/set per record + the schema
  domain.js        # pure logic / helpers (no React, no I/O) — the testable core
  theme.js         # export const CSS = `...`  (split the stylesheet here once it's large)
  chat.js          # the window.mobius.chat integration, if the app has one
  ui/
    <Feature>.jsx  # one file per view / feature; headers, sheets and states come from `@mobius/ui`
  static/          # installer-owned assets; import logical x as ./static/x
```

- **Keep the literal `export default` in `index.jsx`** — the compiler entry
  point. Siblings import relatively (`./storage.js`, `./ui/Editor.jsx`) and the
  explicit apply recompiles when any accepted source sibling changes.
- **Split the stylesheet as a `.js` exporting a CSS string** (`export const
  CSS = \`...\``), NOT a sibling `.css` import — the single-module compiler
  rejects CSS side outputs. A `.js` CSS string is just JS and serves fine.
- **Headers, sheets, menus, fields and states come from `@mobius/ui`** — import
  them where they are used, don't copy them into the app. `ui/` holds the app's
  own views.
- Don't pre-abstract. Colocate first; split when a real second concept appears.
  An over-split trivial app is as hard to read as an over-grown one.

### Deleting an app — reversible for 7 days

```bash
python "$SCRIPTS_DIR/delete_app.py" <id> --confirm   # id from list_apps name: "<exact display name>"
```

Delete is a **soft delete**: the app is tombstoned and its saved data is kept for
7 days, then purged. Recover within the window with `POST /api/apps/{id}/recover`
(or, for a store app, just reinstall it) — see `undo-and-restore.md`. Before deleting:
verify the app exists, tell the partner which one (name, id, description), and
ask for confirmation ("Delete [name]? You can recover it for 7 days."), then
delete. Exact-name lookup can return several apps; choose by numeric ID and
never by list position. The delete helper returns the recovery receipt. Record
creates and deletions in this chat's note (`chats/$CHAT_ID/index.md`) in the
same turn; updates skip the note unless they revealed something non-obvious.

---

## Extending the agent — skills and system-prompt fragments

An installable app can teach or reshape the agent two ways through its
manifest, layered by how always-on they are:

- **A skill (read-on-demand).** `"skills": ["<name>.md"]` — the named file
  (also a root-level entry in `source_files`) is copied to
  `/data/shared/skills/<name>.md` on install and deactivated on uninstall. It
  is a *reference the agent Reads when a matching task comes up*, not always in
  context — use it for how-to detail: build steps, workflows, gotchas. Pages
  ships `pages.md`. Max 5 per app, ≤ 256 KB per file; ids are a global
  namespace, so pick a distinctive one so two apps can't collide.
  A long skill can instead be a **folder**: `"skills": ["<id>/"]` ships
  `<id>/SKILL.md` plus sibling `.md` files directly inside the folder (each
  also in `source_files`) to `/data/shared/skills/<id>/`. Keep SKILL.md a
  short core whose relative Markdown links point at its sibling mode files
  (a `publish.md` section, say), so agents re-read only the core plus the one
  file a step needs. Contribute
  ships `contributing/` this way.
- **A system-prompt fragment (always-on, while installed).**
  `"system_prompt": "<name>.md"` (also a root-level `source_files` entry) —
  the file is appended to the base system prompt for EVERY chat, but ONLY while
  the app is installed; uninstall removes it. Chats read it from the app's
  last applied version, so an edit reaches chats started after the next
  apply, never while it is still being written. Use it for a short,
  always-relevant default the agent should carry without being asked, and keep
  it tight — it costs tokens on every session. Memory ships `memory-core.md`;
  Pages ships `pages-core.md`. Max 256 KB.
- **Agent tools (callable by every agent run, while installed).** `"tools"`:
  up to 16 entries requiring `name` (`^[a-z][a-z0-9_]{0,39}$`),
  `description`, and `input_schema` (a JSON Schema `object`). Optional boolean
  `always_load` controls eager tool discovery. Optional boolean `routine`
  marks bookkeeping whose successful result the owner never needs to act on
  (a save or a log): the chat folds such a call into the surrounding activity
  instead of giving it its own row, and a failed call still shows. Möbius has
  no wording of its own for an app's tool: its row reads as the app and tool
  name with the first argument ("Notes add entry: Launch plans") unless the
  app declares an activity card for it (below). Requires a
  `service`: agents see `<app slug>_<name>`, and each call reaches the service
  as `POST /tools/<name>` with body `{"arguments": ..., "call": ...}` and the
  app's own authority (`backend/app/app_tools.py`). Only the platform reaches
  `tools/`: HTTP calls to the service there get 404, so `call` is trustworthy.
  A non-public service also gets `limited_providers`, the provider ids (e.g.
  `["claude"]`) whose runs recently hit a usage or rate limit; a tool that runs
  a provider CLI itself can skip those instead of failing first. Helpers get the tools too:
  the request's `actor` has `delegated: true` for a helper. Current helpers
  use one trusted mode and report `access: "write"`; `"read"` remains only as
  a defensive value for a retired or orphaned delegated identity, not a
  selectable read-only sandbox. Validate inputs and authority for every tool.
  Tool calls run on their own concurrency lane that is NOT serialized
  per app (unlike a service's private/public requests), so several — from this
  chat, other chats, or helpers — can reach the service at once; a tool that
  writes must do its own file or database locking. Keep tools few.
- **A tool that needs the owner's yes.** Spending money, publishing or deleting
  should be the owner's decision, and an agent saying "they agreed" is not
  proof. Add `"owner_approval": true` to the tool. When a call needs a yes, the
  service does nothing and answers status 200 with only
  `{"needs_approval": {"title", "facts", "links", "state"}}`: `title` is one
  plain line saying exactly what will happen (at most 160 characters; Möbius
  puts your app's name before it), and the rest
  is optional: `facts` (up to 20 `{"label", "value"}`, with everything the
  owner must know, such as the cost or the full text that goes out), `links`
  (up to 4 `{"label", "url"}`) and `state` (any JSON up to 4 KB, never shown).
  Möbius shows that on its own card in the chat, naming your app, and tells the
  agent to wait. After the owner's tick the agent makes the same call again,
  and the body then also carries `"approval": {"id", "approved_at", "state"}`.
  That field comes only from Möbius, so act on it and on nothing in
  `arguments`. A tick covers that exact call in that chat and is used once,
  even if your service then fails; a tick given to one
  version of your app never reaches another. Before acting, compare `state` with now
  (the price, the version) and answer `needs_approval` again if it changed.
  Decide per call: a free or harmless one can simply run. Helpers, app agents
  and conversations an app created cannot ask, and their agent is told so.
  Your own screen needs none of this for a button the owner presses there.
- **Python dependencies for a service or Python job.** Without a declaration,
  these run on the platform's interpreter and borrow its libraries, which can
  change on any platform update, and anything installed live disappears when
  the container is replaced. To own them, commit a complete
  `pip-compile --generate-hashes` lock (list it in `source_files`) and declare
  `"python": {"lock": "requirements.lock"}`. Apply or install then builds the
  app's own environment on `/data` from wheels only. It checks the environment
  by running the service's setup code, which is your code; a Store install
  runs it before the owner approves the app. On a host that can build agent
  rooms the check has no network, the source and environment are read-only,
  and only `APP_STORAGE_DIR` is writable, so module-level setup must not
  connect anywhere or write next to its source; a `PermissionError` on Apply
  means it tried. The
  service and every job then run with the environment first on `PATH`, and a
  `#!/usr/bin/env python3` job uses its interpreter. If a package fails to
  build, the Apply fails and names it. After a platform update that changes
  Python, the service returns 503 and jobs fail until you Apply again. Details
  are in `CAPABILITIES.md`.
- **System packages and other installs.** Anything else the app needs installed
  in the container, such as a Debian package or a global npm tool, is lost on
  the next image unless `mobius.json` declares it under `"setup"`. The format
  and the rule are in `platform-maintenance.md` ("Dependencies").
- **A model provider (models in the picker for every chat and agent).**
  `"model_provider"` declares one HTTPS provider, its vault key and its models;
  the contract is `MODEL-PROVIDERS.md` in the platform repository. Add
  `"runtime_models": true` when the app learns of models while running (a
  fine-tune that finished, a model the owner types in): it then adds or removes
  them with `PATCH /api/auth/providers/app-<id>/runtime-models`
  (`{"upsert": [rows], "remove": [ids]}`) or replaces them all with `PUT`
  (`{"models": [rows]}`), using its own token, without an update. Rows follow
  the same rules as the manifest's `models`; the endpoint, key and
  `default_model` stay the declared ones. For a large catalogue where the owner
  picks the whole list and its default, add `"chosen_models": "<file>.json"`
  instead and write `{"models": [rows], "default_model": "id"}` to that file
  through the storage API; a valid list replaces the declared models. Neither
  flag asks for a new permission in an update review. Settings does not list an
  app's provider, so give the app a button that calls
  `window.mobius.modelControls.open()` (check that it is a function): Möbius
  shows the owner which models the picker offers and which one runs background
  tasks. It resolves when the sheet closes.

Anything that depends on your app being installed belongs in its fragment (the
always-on default) and/or its skill (the how-to). A not-installed app then
contributes nothing, and the owner can see which installed apps extend the
prompt in the Skills app.

### App-owned agent activity cards

An app can declare an activity card for either an agent tool it exposes or a
script its skill asks the agent to run. This is presentation only: it grants no
storage, network, or execution authority. The shell authenticates the app,
tool, or command; the app owns all domain language and result links.

The command form names one of its source scripts:

```json
"agent_activities": {
  "lookup": {
    "entry": "lookup.py",
    "arguments": 2,
    "running_label": "Searching"
  }
}
```

The entry must also appear in `source_files`. The agent must invoke it as one
simple direct command (optionally through Python or `bash -lc`) with exactly the
declared number of arguments. Shell composition is intentionally not
recognized. On completion, print one compact JSON receipt as the final line:

```text
MOBIUS_APP_ACTIVITY_V1:{"activity_id":"lookup","status":"succeeded","label":"Found 2 notes","detail":"Complete catalogue.","resources":[{"label":"Quiet interfaces","summary":"Prefer calm UI.","intent":"note:quiet-interfaces"}]}
```

`status` is `succeeded`, `empty`, or `failed`; `label` is required. `detail`,
`warning`, and up to 128 `resources` are optional. A resource needs `label` and
may add `summary` plus an app-owned `intent`; the shell opens that intent only
inside the authenticated declaring app. An app that pages one operation across
several calls (to fit a provider's tool-output limit) gives each page's receipt
the same optional `operation_key` (up to 160 letters, digits, `.`, `_`, `:` or
`-`). The chat folds that app's receipts sharing a key within one answer into
the first call's row, showing the latest status and wording with every page's
resources. Other receipt fields remain ordinary command output for the agent
and are ignored by the shell, so a retrieval app can carry its own cursors,
page metadata, and protocol without teaching the platform any of those
concepts. Keep the receipt bounded and print it last.

The tool form instead names one of the app's `tools`, so a call to that agent
tool shows the card while it runs:

```json
"agent_activities": {
  "lookup": {
    "tool": "search",
    "running_label": "Searching"
  }
}
```

The `tool` must be one of the app's declared `tools`, and each tool triggers at
most one card. The card settles from the same `MOBIUS_APP_ACTIVITY_V1:` receipt
line, which the tool's service returns in its result text (the shell reads that
line whether the provider reports the result as text or as the JSON of an MCP
result object). Everything else about the receipt is identical.

### App blocks in assistant replies

An app's skill or fragment can ask the agent to show something the app owns as
a fenced `mobius-app` JSON block in its reply. Only the owner's assistant
replies render it; owner messages, peer notes, helper summaries, documents,
errors and every other Markdown surface keep it as code. The block is a
conversation-written snapshot and a destination, never authority: opening it
starts nothing and approves nothing.

````text
```mobius-app
{"app":"example","intent":"open:item-42","title":"Item 42",
 "facts":[{"label":"Source","value":"owner/repo","href":"https://github.com/owner/repo"}],
 "badges":[{"label":"Ready","tone":"success"}]}
```
````

Lengths count JavaScript characters (UTF-16 code units); the whole JSON is at
most 16384.

- Required: `app` (installed slug), `intent` and `title` (1-240). An intent is
  `kind:payload`: `kind` is 1-32 of `a-z`, `0-9`, `-` starting with a letter;
  `payload` is 1-256 printable ASCII characters with no whitespace. Invalid
  JSON or a bad required field leaves an ordinary code block.
- Optional: up to 8 `facts` `{label (80), value (240), href?, lines?}`; up to 3
  `badges` `{label (40), tone}` with tone `success|attention|danger|accent|neutral`;
  up to 12 `items` `{title, intent, facts? (up to 4), badges?, action?}`;
  `action` `{label (40), intent}`; `inline` (default `true`; `false` is a
  link-only snapshot without actions); `expand` (default `true`; only the
  JSON boolean `false` turns it off: no "Show details here" and no inline
  app view ever, and an action opens the app at its intent like a link;
  passive sessions and their Confirm are unaffected. Use it when every item
  already links to its own entry in the app); `expand_label` (40); `height` (240-640,
  default 480; a non-number is ignored). `href` is kept only for an
  uncredentialed `https:` URL. Text is validated, never truncated: a field
  over its limit (in parentheses) is invalid, so its fact, badge, item or
  action is dropped and an over-limit `expand_label` falls back to the default.
  An item title follows the root rule (1-240), and invalid facts don't use up
  the 8 slots. A field of the wrong JSON type (an object, array or null where
  a string or number belongs) is invalid the same way and never breaks the
  reply.
  Every intent field has the same bound. A repeated item intent or badge
  label keeps only its first entry.
- A fact that is a change size may add `lines: {added, removed}` (whole
  numbers, 0 to 1e9): the host then draws its value as "+added −removed",
  the added count in the theme's green text colour and the removed count in
  its danger text colour, with the signs kept so colour is never the only cue
  and a spoken name ("64 lines added, 12 removed"). Keep the same text in
  `value` (for example "+64 −12"): an older host shows it instead, and a fact
  with invalid `lines` shows `value` too. Nothing else is coloured this way.
- An item is drawn as its title over one quiet metadata line, its facts
  joined by a dot, each with its visible label. `"item_facts": "values"` opts
  the block in to value-only rows (labels kept for assistive technology); use
  it only when every value reads on its own ("owner/repo", "3 files · +88
  −21"). An app's confirmation rows keep visible labels unless the block
  also sets `"confirm_facts": "values"`, which draws them value-only too
  (labels kept for assistive technology). Set it only when each confirmation
  value still reads on its own at approval time. Older hosts ignore it and
  keep the labels.
- Every block links to `/shell/?app=<slug>&intent=<intent>`, and each item to
  its own intent. Nothing app-owned runs until the reader clicks the expand
  control or an action; the app's ordinary view then opens in the transcript
  with that one intent. That embedded view may open a chat or an app, nothing
  else, and never restores or overwrites the app's saved place in the shell.
  If the app is not installed, the block keeps its snapshot and says so.
- An ordinary link to one item, `/shell/?app=<slug>&intent=<kind>:<item>`, alone
  in its paragraph is drawn as a card with the app's icon and name. Two kinds
  also show a picture, read from the app's own storage: `map:<id>` from
  `maps/<id>.json` (`center` as `{lat, lon}`, `zoom`, `places`), and
  `artifact:<id>` from `versions/<id>/v<n>.html`, where `<n>` is
  `current_version` in `artifacts/<id>.json`.
- Every block is captioned "From this conversation": its title, facts and
  badges are the agent's words, not status the app verified. The caption is
  hidden only while a passive session shows the app's own confirmation rows.
- `"status_placement": "footer"` opts an inline block with an `action` and
  `"expand": false` in to a compact card: there is no header row, and the
  title, its mark and badges sit in the footer beside the control, under the
  app's name, which the host always draws there. The footer keeps its height
  while the control is hidden (for example while your title reports work),
  your rows' `links` are drawn in that footer in place of the control, and
  the "From this conversation" caption is kept for assistive technology only.
  Only the block sets this; an app report cannot. On any other block (no
  `action`, an inline view, or not `"interaction": "inline"`) it is ignored,
  as it is by older hosts: they draw the ordinary card.
- To act on many records, put a short app-owned handle in the intent (for
  example `send-batch:sel-7f3a`) and resolve it in the app to the exact
  records it names. A twelve-id list does not fit the 256-character payload.
  The handle is a reference, never approval.

### Passive block sessions

A block with `"interaction": "inline"` can show live status and an in-place
Confirm without the reader opening the app. It needs all three of:

1. `"capabilities": {"chat.blocks.passive": {"version": 1}}` in `mobius.json`,
   accepted by the owner and applied (the editable manifest alone is never
   enough; the frame checks the exact applied bundle's SHA-256 before running);
2. `export const appBlockSessions = true` from the entry module;
3. a default component that, given `props.blockSession`, exchanges the
   messages below. Its output is never shown.

Otherwise the block is static. An "unsupported" result belongs to the applied
revision that gave it: after the app is updated, the block negotiates again. While the block is near the viewport the host
runs a hidden, inert instance of the app; it cannot navigate, open chats or
apps, or use other host requests, and it never reads or writes the app's saved
shell place. At most 3 idle hidden instances run per app (the blocks nearest
the viewport, measured as the page scrolls); further blocks stay static with
an explicit open unless they have a saved display (below), and an instance that reports `retain` always keeps its frame.
An idle instance is released when its block leaves the viewport, but the block
keeps showing your last complete (not `loading`) report, read-only, for the
same block, app revision, chat and `latest` verdict. Scrolling back does not
start your app again; it reads again on the next entry after a refresh hint it
did not answer, or when that saved display no longer applies. A tap on a
saved action starts a new document and sends `activate` only once that
document has reported the action as available; Confirm, Cancel and asks are
never sent from a saved display. A tapped block gets a hidden instance at
once, even when the idle ones are taken. If the block leaves the viewport
area before that instance is ready, the tap is dropped, never sent later.
A view the reader opened in a static block stays open until they close it,
even if a slot frees up. Module startup and
session hydration must be read-only. The host draws every control; the app
reports state.

**`actions[].intent` is untrusted.** The actions in `blockSession` and
`app-block-init` come from the block, which the conversation wrote; any text
the agent read can steer them, and a hidden instance mounts just because the
block scrolled into view. Use an intent only to look up your own data for
display. Never act, publish, or change state because of an intent at startup
or on `app-block-init`; act only on an owner `confirm`, and check that
request against your own data first.

`props.blockSession` is `{sessionId, generation, actions, items, features,
context, checkpoint, retain, recoveryError, subscribe(cb), setState(state)}`, where `actions` is
`[{key, intent, label}]` and `key` is the action's intent, and `items` is
`[{intent}]`: the block's item intents in card order, after the host's
validation and deduplication (an empty array when the block lists no items).
Like `actions[].intent`, `items` is agent-printed and untrusted: it tells a
single block-level action which records the card shows, but re-verify every
intent against your own data before you build a confirmation, and build that
confirmation list from your data, never from the block.

`context` is attested by the chat host, never read from the block:
`{chatId, latest, intent}` when the block is in a chat transcript, otherwise
`null`. `chatId` is the chat the block is rendered in, `intent` the block's own
parsed intent, and `latest` is whether it is that chat's newest block with the
same app and that `intent` (check `intent` before relying on `latest` as
"newest of my kind": a block printed with another intent is its own group); it changes to
`false` (in a new `app-block-init`) as soon as a newer one appears. Use
`chatId` to scope what the block shows to that chat's own data, so a block
printed in one chat can never act on another chat's records; use `latest` to
let only the newest block of a kind stay live. The host does not lock older
blocks itself: their controls still send events, so report them `hidden` or
`open` when your app wants only the newest one to act. The host also posts
window messages; read them with `subscribe` or a `message` listener that checks
`event.source === window.parent`:

- `{type:'moebius:app-block-init', sessionId, generation, actions, items,
  features, checkpoint, retain, recoveryError}` when the session envelope
  changes. `features` lists what this host draws beyond the original report
  fields: `"row-state"` means `title`, `items`, `itemFacts`, `open` and the
  `accent` tone below. Without it the host ignores them (and draws an `open`
  action as an ordinary button), so keep your older presentation there.
  `"rows-v2"` means `rows`, `titleTone`, `titleBusy`, `context` and
  `app-block-refresh` below; a host without it sends no `context` and ignores
  those fields. `"lines-v1"` means a row's `lines` below; without it put the
  change size in `meta` as text. `"ask-v1"` means `ask` below; it is listed
  only when the owner has also granted your app `chat.blocks.ask`.
  `"tap-confirm-v1"` means `direct` in the confirmation contract below.
- `{type:'moebius:app-block-refresh', sessionId, generation, reason}`, a hint
  to re-read your own state: `reason` is `turn` (a turn in this chat
  settled) or `visible` (the tab became visible again). It is sent only to a
  mounted document of a visible chat, carries no data and grants nothing.
  Read cheaply (local storage); leave network checks to an owner action.
  The document is not reloaded for it; report again if your state changed.
- `{type:'moebius:app-block-action', sessionId, generation, key, event, nonce}`,
  `event` one of `activate | confirm | cancel`. Each reader click sends one
  event; the host sends no other event until you acknowledge that `nonce`.
  **Only `confirm` may cause an effect** (publish, write, send, spend).
  `activate` asks you to prepare: read, then report `confirming` with the
  exact list, or say why nothing can be done. `cancel` withdraws a
  confirmation. Neither may change anything outside your document. The host
  relies on this: a `confirm` still unacknowledged when the document reloads
  is held for recovery, while an unacknowledged `activate` or `cancel` is
  simply discarded and the controls come back. An action that needs no list
  still goes through `confirming`. A `confirm` also carries `confirmation`,
  the list that was on screen when it was pressed, as the host read it
  (`title` and `facts`), and a one-tap one carries the button's `label`.

A message for another session or document `generation`, or for a module without
the export, is stopped before any app listener sees it. A reload or app update
starts a new generation; the previous document's controls are discarded.

Report state with `setState(state)`, which stamps `type`, `sessionId` and
`generation` for you, or by posting
`{type:'moebius:app-block-state', sessionId, generation, ...state}` to the
parent yourself. `generation` must be the number from this document's
`blockSession` (the same value every `app-block-init` carries). A reload keeps
the frame's window, so the host cannot tell documents apart by sender: it drops
any report with a missing, older or newer generation, acknowledgements
included.

- `actions`: up to 24 `{key, label?, disabled?, busy?, hidden?, open?,
  confirming?, confirmation?, direct?, note?, tone?, status?, statusTone?, links?,
  badges?}`, one per key from `actions` (a key you do not report stays
  "Loading…"; use `hidden: true` to remove its control). Unknown keys are
  dropped. Text is plain and bounded (`label` and `status` 40, `note` 500);
  `links` are up to 12 `{label, url}` with uncredentialed `https:` URLs; tones
  are `neutral|success|attention|danger|accent`; `badges` replaces the block's saved
  badges for that action (omit to keep them, `[]` to clear them). `status` is
  drawn as a small pill in its tone and `note` as one plain line beside the
  control, never in a warning colour. `busy` adds a spinner to the disabled
  control. `open: true` turns the control into a link that opens the block in
  your app (the block's own intent) with `label` as its text; it sends no
  event, so use it when nothing can be done from the chat. It is ignored while
  the action is confirming.
- `title` (120): plain text that replaces the block's saved title while your
  document reports, for a header that says what happened ("3 pull requests
  opened"). It is your app's framing, not something the host verified, and it
  stays while a confirmation is open. Outside a confirmation, and unless you
  report `rows`, the caption then reads "Rows from this conversation",
  because the rows are still the block's. Omit it or send `''`
  to keep the saved title.
- `titleTone` and `titleBusy` (`rows-v2`): a small mark before your live
  `title`: a spinner while busy, a check for `success` or `accent`, an
  exclamation mark for `attention` or `danger`, nothing for `neutral`. The
  title's words must say the state; the mark only reinforces it.
- `rows` (`rows-v2`): your own list for the block, up to 12 `{title (120),
  meta? (160), lines?, pill? (40), tone?, busy?, links?, intent?}`. They replace the
  block's saved items and root facts for display, and the "From this
  conversation" caption goes, because nothing saved is shown. `meta` is one
  quiet line under the title (for example "owner/repo · +12 −4"); with
  `lines-v1`, `lines: {added, removed}` is drawn at the end of that line as a
  coloured change size, as for a fact, so leave it out of `meta`; `pill` a
  status pill in `tone` with a spinner when `busy`, `links` up to 2 `{label
  (40), url}` with uncredentialed `https:` URLs, and `intent` an app intent
  the row's title opens in your app. Rows carry no controls: while you report
  rows, item actions are not drawn, only the block's own action. A complete
  confirmation still owns the block while it is open, and while an action is
  confirming without a complete list the saved card is shown, exactly as
  without rows. Omit `rows` to keep the saved items; `[]` shows none. With no
  rows, no visible action and no `summary`, the block folds to one quiet line
  (your `title`, for example "Continued below"); when it is not the chat's
  newest block of its kind, that line offers "Jump to latest" (which moves
  focus to the newest block) in place of its open link.
- `itemFacts: "values"`: the same value-only row facts as the block's
  `item_facts`, for rows whose values read on their own. Confirmation rows
  keep their labels.
- `items`: up to 12 `{intent, status?, statusTone?, busy?, note?, links?}`,
  live state for the block's listed rows, matched by the row's `intent` (the
  intents in `blockSession.items`); unknown intents are dropped and the first
  report for an intent wins. `status` (40) is a pill with `statusTone`, `busy`
  adds a spinner to it, `note` (200) is one short plain line under the row,
  and `links` are up to 2 `{label (40), url}` with uncredentialed `https:`
  URLs, opened outside Möbius. Row state is decoration only: it adds no
  control, is hidden while a confirmation owns the block, and is dropped while
  the block is held for recovery.
- `ask` (`ask-v1`): `{refs: [{id, code, rev}]}`, 1 to 12 references to things
  in your app that the chat's agent should fix ("Fix in chat"). Each `id` is
  1-128 of `A-Za-z0-9._-` starting with a letter or digit, each `code` a
  lower-case `snake_case` word of 2 to 48 characters (`^[a-z][a-z0-9_]{1,47}$`),
  and each `rev` a lower-case hex token of 7 to 64 characters naming the state
  you report (for example the item's current version hash, or a digest of its
  last failure). Any other ref drops the whole ask. You supply no words: the
  host draws its own **Fix in chat** button as the block's one action, in
  place of yours (while it is shown none of your controls are drawn), and on
  the owner's tap it sends this owner message in the chat, which starts (or
  queues behind) a turn:

  ```
  Please fix what the <app slug> card in this chat flagged:

  `<app slug> · <id> · <code>`
  ```

  with one line per ref (`rev` is not shown). Your document gets no event, and
  the ask causes no effect in your app: only `confirm` can. Document what your
  codes mean in your app's skill, so the agent knows what to do. The host
  ignores `ask` while any action is confirming or busy, during recovery,
  without admission, outside a chat transcript and on any block that is not
  that chat's newest of its app and intent. The message's client id is a hash
  of the chat, the block's saved content (app, intent, title and the intents
  it lists and acts on) and the refs with their `rev`, so the server posts one
  ask about one state once, however often it is tapped, retried or reloaded,
  on any device; after a duplicate the button says "Requested in chat". Change
  `rev` when the state changes (the agent restaged, a new failure) and the
  owner can ask again. The block identity is its content, not its position:
  two identical blocks in one chat share their asks, by design. After a tap
  the button reads "Requested in chat" (announced politely) until a turn in
  the chat settles. Omit `ask` (or
  report `null`) when nothing needs the agent. An ask needs
  `"chat.blocks.ask": {"version": 1}` in `mobius.json` beside
  `chat.blocks.passive`, accepted by the owner and applied; without it the host
  neither lists `ask-v1` nor draws an ask, so keep your earlier action.
- `notice` (500) and `summary` (240): plain text shown in the block.
- `loading: true`: this report is an incomplete read, not an empty result
  (for example while you read local storage after a refresh). The host keeps
  showing your last complete report and sends no owner event until a report
  without it arrives, so always follow up with `loading: false` (or omit it),
  including when the read failed, or the failure stays hidden behind the old
  display. Older hosts ignore it and draw the report as it is.
- `ackNonce`: the `nonce` of the last owner event you accepted. Acknowledge
  without acting twice on the same nonce.
- `retain: true` while you own a confirmation, an operation in progress or an
  unknown outcome; the host then keeps your document alive offscreen and does
  not replace it with an app update. If an update removes the capability or
  its applied admission while you retain, the block keeps your document and
  its checkpoint, sends no new owner event, and tells the reader to open the
  app to check the result; it becomes static once you release. Release it
  only after cancellation or a settled result.
- `checkpoint`: `{id (1-128), data (string, at most 32768 UTF-8 bytes)}` or
  `null`, opaque to the host and returned in the next document's
  `app-block-init`. Put only what is needed to recover an unresolved outcome
  in it, never an approval or a request to replay. A new document must report
  `checkpointAck` equal to the checkpoint `id` it imported before its controls
  are enabled; until then they stay disabled. `recoveryError: true` reports a
  checkpoint you could not use and keeps the block locked with a note to open
  the app.

**Confirmation contract.** To ask for Confirm, report the action with
`confirming: true` and `confirmation`: the complete, current list of what
Confirm will do, `[{title, facts: [{label, value, lines?}]}]` with 1-256 items,
at most 8 facts each and every text 1-512 characters (`lines` is a change
size, as for a block fact; `value` stays required). Only one action may be
confirming at a time, and a `hidden` action never is: if two or more report
`confirming: true`, the host enables no Confirm, shows no list, and asks the
reader to open the app. Describe the exact targets your app will act on now,
from your own data, not the block's saved snapshot. While it is open, your
list owns the block: its items are the block's only rows, in the same layout
(title, then facts, linking nowhere), and the saved facts, rows, other
controls and "From this conversation" caption are hidden. The confirming
action is drawn once, in the block's footer, as "Not now" and Confirm, even
when it is an item's action or several placements share its key. No heading
or explanation is added: give each item the facts the card's own rows show,
and the rows look the same before and after the press unless something
changed. "Not now" brings the saved card back. The block's saved badges are
hidden unless you supply `badges`. Facts of up to 512 characters wrap inside
the block. The host never shortens the list: a missing, empty, oversized or
malformed `confirmation` keeps the saved card and Confirm disabled, and shows
"Open the app to review this action. Its full current identity is unavailable
here." Confirm stays disabled until, during this showing of that exact
confirmation (the action and its list), both the first and the last of your
rows have been on screen at least once (as observed after this showing's own
layout; a position under an earlier list never counts), and then Confirm
itself has been on screen in a visible page for about 500 ms without
interruption. The rows are drawn above Confirm, so reaching the first row
means scrolling up through the list; a jump past the middle is not detected.
A showing ends, and the next one starts from nothing, when the list changes or
disappears, when Confirm or "Not now" is pressed, or on reload; Confirm
leaving the screen or the page being hidden restarts the delay. So a
double-click on the action, a list swapped just before a click, or a list
whose first row was never on screen never sends `confirm`. Treat
`confirm` as a request: check it again in the app before acting, and report
`busy` and then the result.

**One-tap confirmation** (`tap-confirm-v1`). When the list you would show
after `activate` is already known from your own data, report the action as
`confirming: true` with that `confirmation` and `direct: true` from the start.
The list is drawn as the block's rows, and the action is one button under its
own `label` (no "Not now"; nothing is pending to cancel) that sends `confirm`.
It arms exactly like Confirm above. Because no `activate` ran first, the
`confirm` approves only the list that was on screen: re-check in the app, act
only if what you would do is still exactly the message's `confirmation` and
`label`, and otherwise do nothing, report why, and show the current list for a
new press. Compare with the message, not with your last report: the reader may
have pressed just before the host drew it. A new list or label starts a new
showing. Report `direct` only while `context.latest` is true: a confirming card
keeps its document loaded. A host without the
feature ignores `direct` and draws "Not now" and Confirm, so keep `activate`
there.

---

### Adding to Möbius's screens

An app can put buttons on chat replies, the message box and the sidebar's item
menus, draw its own component in a chat, and change parts of Möbius itself
(below). Declare it in `mobius.json`:

```json
"contributes": {
  "actions": [
    {"id": "save", "title": "Save to Notes", "in": ["message"], "opens": "saver"}
  ],
  "components": [
    {"id": "saver", "title": "Save to Notes"}
  ]
}
```

- An **action** is a button; pressing it opens one of the app's components. It
  may sit in `message` (the "…" under a finished reply), `composer` (the Brain
  menu and the `/` menu), and `chat`, `app` and `project` (that item's menu in
  the sidebar). `title` is what the button says, at most 40 characters: name
  the result ("Save to Notes").
- A **component** is what the app draws, in its usual sandboxed frame with the
  permissions the owner accepted. With `"in": ["reply"]` an agent can also write
  it into an answer, and with `"in": ["new-chat"]` it draws over a new chat
  (both below).
- None of this is a permission of its own, except reading what is typed in a new
  chat (`chat.draft.read`, below). A Store app that asks for permissions adds
  nothing until the owner has answered them when first opening it, and that
  answer covers all of this.
- A place this Möbius does not know is left out. If a component cannot start or
  crashes, Möbius shows what was there without it, so never make one the only
  way to reach something.

**What a component is given:** `component` (its id), `place`, and `data`.
Opened by an action, `data` is `{action, item}`:

| Where | `item` |
|---|---|
| a reply | `{kind: "message", chatId, messageId, text, markdown}`: its words, and the same with formatting |
| the message box | `{kind: "composer", chatId, draft}` |
| a chat, app or project | `{kind: "chat" \| "app" \| "project", id, name}` |

In a `reply`, `data` is the block's own. All of it is untrusted text: validate it, and do nothing with an effect until
the owner acts in the component.

**A component** is drawn by the app's entry module, which must export
`appBlockSessions`. When `props.blockSession.features` has `component-v1`, draw
the component instead of the app's screen, and report its size:

```jsx
export const appBlockSessions = true

export default function App({ appId, blockSession }) {
  if (!blockSession?.features.includes('component-v1')) return <Screen appId={appId} />
  const { component, place, data } = blockSession.data
  return <Saver session={blockSession} item={data.item} />
}

function Saver({ session, item }) {
  const root = useRef(null)
  const [active, setActive] = useState(false)
  useLayoutEffect(() => {
    const report = () => session.setState({ view: { height: root.current.offsetHeight, active } })
    report()
    const observer = new ResizeObserver(report)
    observer.observe(root.current)
    return () => observer.disconnect()
  }, [session, active])
  return <div ref={root}>…</div>
}
```

- `height`: CSS pixels, 24 to 640. Möbius shows the title in its place until the
  first report, so report as soon as you can draw. When its usual height is
  known, declare it as `"height"` on the component and that room is kept from
  the start. It opens under the reply, or
  in a small window for the message box and the sidebar.
- `active: true` while it does something the owner started, such as playing or
  downloading. One in an answer keeps running when it is scrolled away only
  while it is active; an idle one there may be let go at any time and starts
  over from `data`. One an action opened stays until it is closed. An app has at most
  one active at a time: a new one closes the earlier if an action opened it, and
  otherwise starts it over, so one in an answer must start idle. Leaving the
  chat always ends it and closes one an action opened, so save what must survive
  in the app's storage.
- `done: true` closes one an action opened; `height` is not needed with it. From the message box, add
  `insert: "text"` to put text into the owner's draft; only the owner sends it.
- One the owner opened with a button may start its sound at once; anywhere else
  a browser wants a tap inside the component first. Be ready for either.
  Take keyboard focus only in one the owner opened: anywhere else they may be
  typing a message.
- `declined: true` when it can draw nothing from what it was given: Möbius shows
  what was there without it.
- It may ask the shell to open a chat, an app or Settings, nothing else; one in
  an answer only right after a press or key in it, so ask first and save after. For an
  app, itself included: `window.parent.postMessage({type: 'moebius:open-app',
  appId, intent}, '*')`; the app then gets
  `{type: 'moebius:app-intent', intent}` as a message from `window.parent`.
- Draw no outer card, background or page padding: the chat or window it is in
  shows through.
- Under a reply Möbius adds nothing around it, so give one an action opened its
  own Cancel or Done.
- The same app may be open elsewhere: what a component saves through
  `window.mobius.storage` reaches the app's other `subscribe()`rs at once.

**A component in an answer.** For something Möbius's own card cannot do (a
player, a picker), the agent writes a block with `"interaction": "view"`, and
the app's `reply` component draws its `data`. Prefer an ordinary block or a
passive session when a card, status or Confirm is enough.

````text
```mobius-app
{"app":"example","interaction":"view","intent":"show:reply","title":"Example",
 "data":{"items":["One","Two"]}}
```
````

An app with several `reply` components also names one with `"component"`.
Without the app, while it waits for the owner's permission, or if the component
crashes, the block is the ordinary card with its `title` and link. `data` is
never shown there, and Copy leaves the block out, so write the answer itself in
the reply. Tell agents in the app's skill when to add the block and what `data`
holds. For a one-off drawing or calculator an agent needs no app: it writes a
live block itself.

**Drawing over a new chat.** A component with `"in": ["new-chat"]` (weather, a
pet, a seasonal touch) covers an empty chat from when something is written until
it is sent. It is see-through and out of reach: taps, focus and screen readers
go to the chat, so draw nothing the owner has to use or read. Its `data` is the
scene, and each change arrives through `blockSession.subscribe(message => …)` as
a message of type `moebius:app-block-init` with the new scene in
`message.data.data`:

| Field | |
|---|---|
| `width`, `height` | the chat, which your frame fills; everything below is in its CSS pixels |
| `composer` | `{left, right, top}` of the message box |
| `picture` | `{x, y, size, src}` of the picture above the greeting (`x`, `y` its centre), or null |
| `edits`, `empty` | a count that grows as the owner writes, and whether nothing is written |
| `pointer` | `{x, y, taps}`, a few times a second, or null |
| `leaving` | the message was sent: finish within two seconds. What is written from then on is another message, which you are told nothing of |
| `text`, `caret` | only with `"capabilities": {"chat.draft.read": {"version": 1}}`: the words, and `{x, y}` where they are being written, or null |

- Nothing shows until your first `setState({view: {}})`; `{view: {done: true}}`
  ends it, also when the owner switched it off in your app.
- It may move the greeting's picture a little, say as something flies through
  it: `{view: {picture: {turn, scale}}}` with each frame that changes it, in
  degrees and from 0.8 to 1.25. Leave `picture` out and it stays as you last put
  it; `{turn: 0, scale: 1}` puts it back, and so does the end of your drawing.
- Ask for `chat.draft.read` only if what you draw answers the words, and still
  work without it. `edits` then grows with about every tenth one: where the
  caret stands and the rhythm of the keys would give the words away.
- It cannot ask the owner anything, copy, or use the microphone, camera or
  calls, whatever the app may do on its own screen.
- At most two drawings run in a chat, one per app (its first such component),
  in the order of the apps' names; the next app takes the place of one that
  ends while the owner writes. Each starts as the owner begins to write, goes
  when the chat leaves the screen, and starts over if the send is refused.
- It runs beside someone typing: keep a frame's work to a few milliseconds, stop
  when nothing moves and while `window.mobius.visible` is false, and respect
  `prefers-reduced-motion`.

### Listing what an app makes

An app that keeps items in its own storage (pages, boards, reports) can show the
ones a chat made in that chat's Brain menu, and let the owner add one to
Projects. Declare where the items are:

```json
"contributes": {
  "creations": {"version": 1, "records": "items", "sources": "sources", "open": "item"}
}
```

- Each item is one JSON record in storage at `<records>/<id>.json`, the id
  1-64 letters, digits, `-` or `_` and equal to the file name:
  `{"id", "title", "description", "chat_id", "created_at", "updated_at",
  "current_version", "versions": [{"v", "chat_id", "created_at"}],
  "related_apps": [{"id", "slug"}], "project_import"}`. Only `id` is required
  for the menu; the rest is read when present.
- A chat lists an item it started (`chat_id`), one any of its `versions` came
  from, and one whose `related_apps` names an app the chat built. Pressing it
  opens your app with the intent `<open>:<id>`, which arrives as
  `{type: 'moebius:app-intent', intent}` like any other.
- With `sources`, an item whose record has `"current_version"` (1 or more) and
  `"project_import": {"template_id": "<an installed project template>",
  "files": [{"path": "index.html", "storage_path": "<sources>/<id>/index.html"}]}`
  can be added to Projects, where it is edited in place in `<sources>/<id>/`
  (each file at the same path inside it; at most 500 files, 100 MiB). Offer the
  button with `window.mobius.projects.importSources()`, which lists your own
  eligible items as `{id, name}`, and `importSource(id)`, which opens the
  Project (PROJECT-APPS.md). An app can list and hand over only its own items.
- Möbius reads records as your app wrote them and shows them as text; a record
  over 1 MiB is not offered for Projects. An older Möbius ignores the
  declaration, and one that knows a later `version` only leaves yours out.

### Changing a part of Möbius

When the owner wants Möbius itself to look or work differently (another message
box, a row above it, a different sidebar or start screen, diagrams in place of
some code blocks), do it in an app rather than in `/data/platform`: an update
then never conflicts with it, and the owner undoes it by removing the app.

```json
"source_files": ["ui/composer.jsx"],
"contributes": {"parts": [{"part": "composer", "file": "ui/composer.jsx"}]}
```

```jsx
import { Button } from 'mobius/page'

export default function Composer({ Original, app, ...props }) {
  return <>
    <div style={{ pointerEvents: 'auto' }}>
      <Button size="sm" onClick={() => props.onInputChange('Plan my day')}>Plan my day</Button>
    </div>
    <Original {...props} />
  </>
}
```

| `part` | What it is | Its props are those of |
|---|---|---|
| `composer` | the message box | `ChatView/ChatInputBar.jsx` |
| `drawer` | the sidebar | `Drawer/Drawer.jsx` |
| `reply` | one whole answer; with `footerPart` `'apart'`, Möbius draws its time and buttons further down, so leave them out | `ChatView/AssistantReply.jsx` |
| `code-block` | one code block, as `token` (`lang`, `text`) | `ChatView/markdown/blocks.jsx` |
| `new-chat` | a new chat's greeting | `ChatView/ChatLandingGreeting.jsx` |

(under `/data/platform/frontend/src/components/`)

- The file's default export gets the part's own props, `app`
  (`{id, slug, name}`), and `Original`: what was there before it. Draw
  `<Original {...props} />` with something around it, with changed props, or
  only sometimes. Prefer this: Möbius's own part keeps improving underneath.
- `"replaces": true` leaves `Original` out: the file draws the whole part, and
  every later change to Möbius's own has to be carried over by hand.
- When several apps change one part, they apply in order of app name, each
  around the one before.
- Möbius's own part may show for a moment before the app's code is in, and the
  change draws the part anew, so keep nothing in it that a restart would lose.
- It runs in Möbius's page with the owner's full access, so only an app made on
  this Möbius can do it; a Store app's parts are left out. Never put code you
  have not read in one.
- It counts as changing Möbius itself. While your turn says that is off, ask
  with an `edit_mode` request before adding a part, or cite the owner's message
  when they asked for this change. Keeping an existing one working needs no
  asking.
- Import `react` as usual, and `Button`, `Spinner` and `apiFetch(path, options)`
  (a signed-in `fetch` for `/api`) from `mobius/page`. There is no
  `window.mobius`; read the app's data with `apiFetch('/storage/apps/<id>/…')`.
- Above the message box, taps pass through to the chat: give your own controls
  `pointerEvents: 'auto'`, as here.
- If it crashes, Möbius's own part shows instead. Code that stopped the page
  from loading stays off until the app changes, and `/shell/?safe=1` opens
  Möbius without anything from apps, in that tab, until the owner presses
  **Turn back on** in the note it shows. Tell the owner that address; from a
  phone's installed app, open it in the browser.
- Apply remembers the version of the part the app was written for. When a
  Möbius update takes away a prop a wrap may use, or changes a part it
  replaces, an agent is asked in a new chat to compare the versions and fix the
  app; `apply_app` marks it as checked.
- What no part covers still means editing `/data/platform` (`mobius-development`).
  A new part is one line in `app_contributions.PARTS` and `part('name', X)`
  around a component declared as `function X({ …its props }) {`, which is what an
  update is compared by (a test checks it).

## Storage — `window.mobius.storage` is the default

Persist app data through `window.mobius.storage` — injected into EVERY mini-app before your module loads, so make it your DEFAULT (not raw `fetch`). It's a read-through wrapper over the storage API: reads are instant (local cache, revalidated in the background) and keep working offline (last-known value overlaid with pending writes — read-your-writes); writes made offline queue and auto-sync on reconnect. Raw `fetch('/api/storage/...')` inside an app has no offline queue/cache and silently drops offline writes.

Storage caching and queuing apply to every app; they do not depend on
`offline_capable`. That flag is a separate product and standalone-surface
promise, covered under *Offline-capable apps* below.

```jsx
// read: your data, or null if the path is absent (never written/removed/404).
const notes = (await window.mobius.storage.get('notes.json')) || []
// write: pass your data DIRECTLY — do NOT JSON.stringify, the runtime does it.
await window.mobius.storage.set('notes.json', notes)
await window.mobius.storage.remove('items/abc.json')
// TYPED variants for non-JSON data — wrong method on a path throws a clear error (never corrupts):
await window.mobius.storage.setText('doc.md', '# notes')      // raw text (.md/.tex/.csv…)
const md = await window.mobius.storage.getText('doc.md')      // string | null (SWR, offline)
await window.mobius.storage.setBlob('photo.png', fileOrBlob)  // binary, ≤25 MiB, offline-cached
const img = await window.mobius.storage.getBlob('photo.png')  // Blob | null (cache-first, offline)
// subscribeText / subscribeBlob mirror subscribe() for those kinds.
// reactive read: cb fires with the current value, then on every change/sync. Prefer this over re-reading.
const unsub = window.mobius.storage.subscribe('notes.json', v => setNotes(v || []))
// When logic depends on complete membership, complete=false means this device
// knows only a partial set; keep prior authoritative state and do not seed,
// erase, or clean up from that result.
const { entries, complete, source } = await window.mobius.storage.listWithStatus('items/')
// list() remains a best-known entries-only compatibility view; collection logic
// that depends on empty vs unavailable must use listWithStatus().
// For a one-file-per-record JSON collection, batch small records with the list.
// Entries outside the server's strict file/page byte bounds omit `content`, so
// fall back to get(entry.path) only for those exceptional records.
const { entries: records, complete: recordsComplete } =
  await window.mobius.storage.listWithStatus('items/', { includeContent: true })
window.mobius.online                        // boolean
await window.mobius.storage.pendingCount()  // unsynced writes — for sync logic only, never rendered as UI
```

`set()`, `setText()`, `setBlob()` and `remove()` resolve `{ synced: true }` once the server accepted the write (removing a path that is already absent counts) and `{ queued: true }` when the server has not accepted it yet: it is saved on this device only and syncs later, or a newer write on the same path replaced it and reports its own outcome. A write the server refuses rejects with an error whose `code` is `'dead_letter'` (with its HTTP `status`), and the local copy returns to the server's value. Catch it where the person acted and tell them; never report a refused delete as done.

Conflict policy for `set()`/`setText()`/`setBlob()` is last-write-wins per path; where a lost edit would matter, either store one file per record (`items/<uuid>.json`) so concurrent edits to different records don't clobber, or compare-and-swap a genuinely shared file (below). In the default opaque shell frame, use `window.mobius.storage`: raw IndexedDB/OPFS cannot open under an opaque origin. A future reviewed high-capability/per-app-origin architecture may add those APIs without weakening the shell-origin default; do not restore `allow-same-origin` to get them today.

### Keys — ask once, then borrow through the vault

Never put API keys, access tokens, or passwords in `window.mobius.storage`, source files, shared storage, chat, or logs, and never build a field that asks the owner to paste a key into the app. Keys live in the owner's key vault (**Settings › Keys**). The owner and the owner's agents may read them; **an app never receives a value**, not in its frame, service or job. An app borrows a key: it names the key and the destination, and Möbius sends the request with the key added.

1. **Ask once.** `POST /api/keys/requests` with the app's own token. It answers `granted`, `pending` or `denied`, and asking again is how the app checks. Nothing notifies the owner: Möbius asks them in a dialog over your app while they have it open (straight away, or the next time they open it), so ask when the owner does something that needs the key. Describe exactly what the app needs: the sites, methods and paths, and how the key is sent (`inject`: a header, with an optional prefix, or a query parameter; headers sites log as metadata, such as `User-Agent`, are refused). A service that needs more than one token (a username and password, an id plus a secret, a secret in the body) asks for a key of several `parts` (`[{name, label, secret?}]`, names only, never values; the owner pastes each on the card) with a matching `inject`: `{type: basic, username, password}`, or `{type: slots, slots: [...]}` placing parts in header templates (`Token {id}:{secret}`), query parameters or JSON/form body fields. A service that signs requests or mints tokens uses `{type: aws_sigv4, ..., service: s3}` (S3-compatible storage only: S3, R2, B2, MinIO; other AWS APIs are refused) or `{type: jwt_bearer, ...}` (Google service accounts, GitHub Apps), and a user's own sign-in (OAuth 2) uses `{type: oauth2_refresh, ...}` (below); the vault signs and the secret never reaches the app. Mark a key-file part `multiline: true`. Parts proposed as not secret are shown in the clear and not redacted, and the part that is the secret itself is always secret. The exact shapes are in the vault design (KEY_VAULT_DESIGN.md, Keys with several parts). Name exact hosts: a request for `*.example.com` is refused, because on a shared domain (`*.workers.dev`, `*.vercel.app`, `*.supabase.co`) anyone can own a subdomain. Only the owner can allow every subdomain, on the key's page. The owner sees the app's name, your reason, the sites and methods and, for a new key, how it is sent; only what they approve takes effect, and the sites they approve are for your app alone. An app may hold at most ten open requests. If the app already has the key and asks for sites it lacks, the answer stays `granted` for the sites it has, lists the missing ones in `sites_not_allowed`, and reports the owner's answer on them in `sites_request` (`pending` or `denied`); asking again is how the app checks. If the owner switched the app off on the key's page, the answer is `paused` and borrows are refused until they switch it back on; tell the owner rather than asking again.

   **Ask in your own page.** By default the owner answers in a dialog over your app. When your page has a natural place for the question (a setup step that says "add your token"), mark it with an empty block element and `const unmark = window.mobius.keys.showRequestIn(element, 'my-key')` (call `unmark()` when the element goes away). Möbius then draws the same request card, paste field included, in that spot instead of the dialog: it is painted by the shell over your frame, so your app still never sees what the owner types, and the element is given the card's height so your page flows around it (zero while nothing for that key waits). The card is cut to the part of your page the element shows in, so it scrolls out of its scroll container, up or sideways, like the rest of its content; it never runs past the bottom of that part of your page, and a longer form scrolls inside the card (the element still gets the card's whole height, so your layout does not change). An area too short to answer in, even fully in view (under about 200 px, like a small inset scroller), has the request asked in the dialog instead, so give the spot room. A header inside that scroll container (`position: sticky`), or fixed over a scrolling page, must be declared with `scroll-padding-top` on the container (or on `html`) for the card to stay clear of it and its taps; a header outside the scroll container needs nothing. When keyboard focus moves into the card Möbius scrolls your page to it, as for any focused control, respecting the same `scroll-padding`. A spot only places a request you already asked for; a request whose key never had a spot still shows in the dialog. Once you have marked a spot for a key, unmarking it (the owner moved to another page) keeps that key's waiting request out of the dialog until your page marks a spot for it again, so ask only where the owner will come back to answer.

2. **Borrow.** Send the ordinary HTTPS request to `/api/keys/use/<key>/<host>/<path>?<query>` with the app's token. Möbius identifies the app from that token, the vault checks the owner's grant and the sites approved for your app, adds the key, and returns the site's answer. HTTPS on port 443 only. Redirects come back unfollowed: the status is the site's 3xx and its target is in the `X-Vault-Location` header (there is no `Location`, so `fetch` never follows it). An echoed key is redacted. Answers stream back as they arrive, so server events and streamed model output work, though the last few hundred bytes of each piece wait for the next one (that hold-back is what keeps redaction safe), so an event can arrive slightly late. Of the site's answer headers only these reach the app: `Content-Type`, `Content-Language`, `Content-Disposition`, `ETag`, `Last-Modified`, `Expires`, `Vary`, `Retry-After` and the `RateLimit*` and `X-RateLimit-*` families. A service or job reads them all. The app's frame is a separate origin, so its `fetch` reads all but `Vary`, and of the rate-limit families only `RateLimit`, `RateLimit-Policy`, `RateLimit-Limit`, `RateLimit-Remaining`, `RateLimit-Reset`, `X-RateLimit-Limit`, `X-RateLimit-Remaining` and `X-RateLimit-Reset`; any other (such as `X-RateLimit-Used`) reads as `null` there. Both read `X-Vault-Location` and `X-Vault-Denied`. A broken-off answer ends as a failed read, never as a short complete one. A borrow ends after 300 seconds. A busy vault answers 429, and so does a borrow while the same app already has 8 running: retry later.

```jsx
const auth = { Authorization: `Bearer ${token}` }
const asked = await (await fetch('/api/keys/requests', {
  method: 'POST',
  headers: { ...auth, 'Content-Type': 'application/json' },
  body: JSON.stringify({
    key: 'openweather',
    reason: 'Shows the forecast for your saved cities.',
    sites: [{ host: 'api.openweathermap.org', methods: ['GET'], paths: ['/data/2.5/*'] }],
    inject: { type: 'query', name: 'appid' },
  }),
})).json()
if (asked.status !== 'granted') { /* show "Waiting for your approval": Möbius asks the owner over this app while it is open */ }

const res = await fetch('/api/keys/use/openweather/api.openweathermap.org/data/2.5/weather?q=Paris', { headers: auth })
if (res.headers.get('X-Vault-Denied')) { /* not approved, or wrong site/path */ }
const forecast = await res.json()
```

**A user's sign-in (OAuth 2: Gmail, Calendar, other Google APIs).** Ask for a key of `parts` `client_id` (`secret: false`, required) and `client_secret`, never a refresh token (clients without a secret are not supported), with `inject` `{type: oauth2_refresh, client_id: 'client_id', client_secret: 'client_secret', refresh_token: 'refresh_token', token_endpoint, revoke_endpoint?, client_auth?: 'post'|'basic'}`. The owner pastes the client on the card and approves the endpoints with the sites. Signing in then fills `refresh_token`, inside the vault: the app sends the owner to the provider's consent page itself (from a click, `window.open`; ask for offline access so the provider gives a refresh token), gets the `code` back at a `redirect_uri` registered for the client, and hands it to `POST /api/keys/<key>/oauth2/exchange` `{code, redirect_uri, code_verifier?}`, which answers only `{signed_in, scope, email}`. `GET /api/keys/<key>/oauth2` answers `{signed_in, token_host, client_id}`, and `POST /api/keys/<key>/oauth2/disconnect` signs out (`{signed_in: false, revoked}`). Borrows are sent with an access token the vault renews and caches; the app never sees the client secret, the refresh token or any access token, and can sign in only a key it may already use. A borrow answers 409 with `code: 'not_signed_in'` before anyone signed in, and `code: 'reauth_required'` once the provider refuses the sign-in: show a sign-in button for both. Signing in decides which account the key acts as for everyone who uses it, so the owner is notified, naming your app, whenever it signs the key in or out (never when the vault renews it). An app's frame has no address of its own for the provider's redirect, so Möbius lends one: register `redirect_uri` from `GET /api/keys/oauth2/redirect` (null when this Möbius has no HTTPS address: keep a paste fallback), call `POST /api/keys/<key>/oauth2/start` for `{state, redirect_uri}`, and open the consent page with them; Möbius finishes the sign-in itself at that address (the code never reaches the app), shows a done page that posts `{type: 'mobius-key-sign-in', ok}` to its opener, and the app re-checks `GET /api/keys/<key>/oauth2`.

**Keeping a credential an API creates.** When an API answers with a new secret (Slack's `apps.manifest.create` returns the app's client id and secret), send `X-Vault-Keep: {"name": "...", "parts": [{"name": "client_id", "field": "credentials.client_id", "secret": false}, {"name": "client_secret", "field": "credentials.client_secret"}]}` with that borrow. On a 2xx JSON answer with every field, the vault saves them as your app's own key, each secret reads as `[kept in key vault]` in the answer, and `X-Vault-Kept` names the key (an app-scoped name: read it, never guess it); `X-Vault-Keep-Refused` says why when it couldn't. The kept key has no sites: ask for it with `POST /api/keys/requests` (its `inject`, such as an `oauth2_refresh` recipe, and `sites`, no `parts`) and the owner approves both on one card. Keeping again under the same name replaces the parts and signs the key out.

```jsx
const GOOGLE = { type: 'oauth2_refresh', client_id: 'client_id', client_secret: 'client_secret',
  refresh_token: 'refresh_token', token_endpoint: 'https://oauth2.googleapis.com/token',
  revoke_endpoint: 'https://oauth2.googleapis.com/revoke' }
await fetch('/api/keys/requests', { method: 'POST', headers: { ...auth, 'Content-Type': 'application/json' }, body: JSON.stringify({
  key: 'google', reason: 'Reads and drafts your mail and shows your calendar.', inject: GOOGLE,
  parts: [{ name: 'client_id', label: 'Client ID', secret: false }, { name: 'client_secret', label: 'Client secret' }],
  sites: ['gmail.googleapis.com', 'www.googleapis.com', 'openidconnect.googleapis.com']
    .map(host => ({ host, methods: ['GET', 'POST'], paths: ['/*'] })),
}) })
const { signed_in, client_id } = await (await fetch('/api/keys/google/oauth2', { headers: auth })).json()
if (!signed_in) {  // on the owner's click; check `state` when the code comes back
  window.open('https://accounts.google.com/o/oauth2/v2/auth?' + new URLSearchParams({ client_id, redirect_uri,
    response_type: 'code', access_type: 'offline', prompt: 'consent', state,
    scope: 'openid email https://www.googleapis.com/auth/gmail.readonly' }))
}
// Where the provider sent the owner back:
await fetch('/api/keys/google/oauth2/exchange', { method: 'POST', headers: { ...auth, 'Content-Type': 'application/json' },
  body: JSON.stringify({ code, redirect_uri }) })
const labels = await fetch('/api/keys/use/google/gmail.googleapis.com/gmail/v1/users/me/labels', { headers: auth })
```

A service or job does the same with its `APP_TOKEN` against `$API_BASE_URL`. The app's Möbius token never travels to the third party; send any other headers the site needs, and choose a key slot other than `Authorization` only when the site authenticates that way. Answers are served with a sandboxing policy, so treat them as data, never as a page. Keep request bodies under 10 MiB and responses under 20 MiB.

An agent setting an app up saves a key the owner provides through a sealed secret request (`owner_input`, kind `secret`; `python3 /data/platform/backend/scripts/store-key.py NAME` as the consumer, saved without sites: the first borrow asks the owner for its site with `request_key`, and you add `--site HOST:METHODS:PATHS` only when the owner already said where the key goes; it refuses to replace a key that already has that name unless you add `--replace`, which you do only when the owner asked to replace it; a failed receipt does not say why, so check `mapi /api/keys` for the name before recording the request) and tests it by borrowing it the same way (`mapi /api/keys/use/NAME/<host>/<path>`). Read the value (`GET /api/keys/<name>/value`) only when a tool needs the raw key, and never print it: command output stays in the chat log. Only the owner's own input can approve an app's request, add an app to a key, give an app or the agents more sites, or switch a paused app back on; the server refuses agents. When you need a key on a site it does not list, or a key the owner has not saved yet, your borrow is refused with an `ask` hint: ask the owner with the `request_key` tool (`key`, a one-sentence `reason`, exact `sites`, optional `inject` for a new key or one nothing sends yet, and your closing `message`). If you may already use the key there, or the owner already said no, it answers at once with no card (`answered_without_card` and the vault's `granted`, `paused` or `denied`) and your turn continues. The same happens when a request for that key is already waiting: the note says where the owner answers it (Settings › Keys, which lists every waiting request, and the asking chat's card while it shows one). Otherwise it saves a key card in this chat and ends your turn, the one owner card that does (everything else is asked with `owner_input` and shown after your turn ends): the chat shows that it is waiting for the owner, who answers on that card (pasting a new key there, never into chat), and the answer resumes you as **Allow** or **Not now**, so do not poll. No notification is sent: the card is the ask. An agent that replaces a key's value or changes how it is sent through `/api/keys` notifies the owner; `store-key.py` writes to the vault directly and notifies no one, so tell the owner when you replace a key with it. To change one thing, send only that field with the key's `revision` (from the list): an omitted `inject` or `grants` keeps the current one. A key whose Agents switch is off can be neither borrowed nor read by agents, and only the owner can turn it back on. Delegated helpers may borrow a key but never read its value.

The vault sends a key only as one of the recipes above. A secret used any other way has no borrow path, so an app cannot use it: a webhook signing secret, HMAC request signing other than S3-compatible storage's SigV4, a private key used other than as a token the vault signs. Do not work around that by asking the owner to paste it into the app.

The old `/api/apps/{id}/secrets/{name}` routes still answer for one release, deprecated, on top of the vault: an app can save, check and delete its own values there, but nothing reads one back with an app token, including the app's own service and jobs. Code that read a value that way stops working when this vault ships; move it to the handshake above.

### Concurrent writers — compare-and-swap, not last-write-wins

`set()` is last-write-wins: the last PUT clips whatever landed between your read and your write. That silently drops edits on any file **several writers touch** — the agent (a chat turn) + cron + the open UI all appending to one `topics.txt`, `index.json`, or a per-day log. When more than one writer shares a mutable file, compare-and-swap instead:

```jsx
// read the value AND its server version, merge, then write conditionally
const { value, version } = await window.mobius.storage.getWithVersion('index.json')
const next = mergeInMyItem(value || [])   // YOUR merge — add your item, don't overwrite theirs
const guard = version ? { ifMatch: version } : { ifNoneMatch: true }
try {
  await window.mobius.storage.durableWrite('index.json', next, guard)
} catch (e) {
  if (e.code === 'conflict') { /* someone wrote first — re-read (getWithVersion) and retry */ }
  else throw e
}
```

`durableWrite({ ifMatch: version })` sends the version as an `If-Match`; the server rejects a stale write with a `DurableWriteError` whose `code === 'conflict'` (`retryable: true`). The runtime does NOT loop for you — you own the merge, so re-read and retry on conflict. For a create-only write pass `{ ifNoneMatch: true }` (conflicts if the path already exists). If the data is naturally per-record, one file per record sidesteps contention entirely — reach for CAS only when writers genuinely share one file. (A React list document can let `window.mobius.createUseDocument(React)`'s `useDocument(path, {mode:'cas'})` do the read-merge-retry for you.)

#### Offline conflict contract

For conditional writes that can queue offline, pass a small JSON `conflictContext` describing the **mutation intent**, not merely the resulting whole document. Several offline writes to one path can coalesce while the runtime retains those opaque intents in order; the combined contexts remain bounded to 64 KiB, and beyond that bound the runtime keeps separate queued writes rather than silently dropping intent. Keep each intent deterministic and safe to apply twice (or carry a stable operation id).

Do not copy a generic auto-recovery callback that writes from inside `storage.onConflict`; its asynchronous delivery and replay lifecycle must be tested with the app's own domain operations. Preserve the conflict visibly and make its resolution deliberate. Whatever triggers resolution, these rules hold:

- **The callback's result is the acknowledgement.** A truthy result from any `onConflict` listener consumes the durable conflict; `false` or `undefined` preserves it. Return truthy only after the conflict is actually resolved, never merely because it was shown.
- **Replay happens on registration, not reconnect.** A preserved conflict is re-delivered when an `onConflict` listener registers (normally the next frame load or remount). Reconnect alone does not redispatch it, and the same conflict can arrive more than once — tolerate repeated delivery.
- **Normalize every retained intent** with `storage.conflictContextItems(conflict.conflictContext)` and apply all of them, not only the latest.
- **Merge against an authoritative base.** Use `getWithVersion()` only when `window.mobius.runtimeFeatures?.authoritativeVersionedReads === true` and the result is not marked `offline`; otherwise keep the conflict preserved.
- **Carry intent onto any recovery write that can queue** by passing the original `conflictContext` with the fresh version guard, so a recovery that conflicts again still has the intent it needs.
- **Queued is not accepted.** A `durability: "queued"` result is not server acceptance, and a separate `pendingCount()` check cannot prove it; only `durability === 'synced'` confirms the write.

**A view showing externally-written data MUST re-read, not load-once-on-mount — and `subscribe()` alone is not the re-read.** A subscription fires on this app's own `set`/`remove` and when its own queued writes sync; a write made from *outside* the running app (an agent chat turn, a cron job) never reaches an open view through `subscribe()` by itself — there is no server push. For a current-session draft, today's log, an inbox — anything the Möbius agent populates while the app sits open — keep the `subscribe()` *and* re-read with `get()` when the view becomes visible plus a modest interval while visible: a `get()` whose server value changed notifies the path's subscribers, so the same callback repaints. A view that only reads once in its mount effect leaves the owner staring at a blank panel after the agent writes. If a view genuinely can't do this, tell the owner up front they must reopen or refresh to see agent-written entries — and never claim the shell remounts a mini-app when your turn ends, because there is no such guarantee (the iframe stays in the LRU cache).

### The `.json`-no-envelope trap (silent data loss)

For `.json` storage paths the body IS the document. The envelope form `{content: JSON.stringify(data)}` is NOT unwrapped for `.json` — the server stores the envelope literally, the app loads back `{content:"..."}` instead of its data, falls through to empty state, and the next save overwrites real data with empty. This looks exactly like "the app forgot everything."

- **`.json`** → write `body: JSON.stringify(data)`, read `await res.json()`.
- **Non-`.json`** (markdown, css, html) → use the `{content: "..."}` envelope.
- Prefer `window.mobius.storage` (above), which handles this for you (pass the object, it stringifies).

### Enumerate, don't probe

There is no `HEAD` on storage (it 405s). GET-probing guessed paths (e.g. `reports/<date>.html` for the last 30 days) is an anti-pattern that leaves an app showing empty — you can't know what an app stored by guessing; you enumerate. Inside an app, use `storage.listWithStatus('prefix/')` when logic depends on knowing membership is complete: `complete:true` is a server or last-known complete membership snapshot with queued writes overlaid; `complete:false` is useful partial knowledge, never proof that the directory is empty. `storage.list()` returns the best-known entries array and is sufficient for non-authoritative display. Outside an app, use `GET /api/storage/apps-list/{appId}/{prefix}` / `GET /api/storage/shared-list/{prefix}` (immediate children, `?limit=` ≤500, opaque `?cursor=`). For JSON record collections, runtime `{includeContent:true}` or raw HTTP `?include_content=true` adds parsed small-file content within strict byte bounds; a complete listing does not guarantee every body is cached, so destructive work must also stop if any required `get()` is unavailable.

### Raw storage API (cron, agent, cross-app `shared/`, non-`.json` blobs)

`window.mobius.storage` only exists inside a running app and is scoped to it. Outside an app, or for `shared/` files, hit the endpoint directly:

```jsx
// GET /api/storage/apps/{appId}/{path} -> 404 if missing, else your data;
// PUT same path, body = your data. /api/storage/shared/{path} for shared files.
const res = await fetch(`/api/storage/apps/${appId}/${path}`, {
  headers: { Authorization: `Bearer ${token}` },
})
```

The extension picks the form (same `.json`-no-envelope rule as above).

Shared storage is owner-written. An app token cannot write or delete there, and it can read and list only `skills/`, `self-reminders.jsonl`, and `memory/` (the last only with a declared `shared_memory` read contract). Every other shared path returns 403 to an app.

### Cross-app feedback

When an app asks the partner for feedback that another agent should notice, store it in the app's own storage as `feedback/<id>.json` via `window.mobius.storage`, so the app owns its audit trail and offline/read-your-writes behavior. Apps cannot write shared storage.

Use a small structured object: `app`, `kind`, `created_at`, `signal`, `text`, and domain context such as `report_date`, `article_headlines`, `source_id`, or `screen`. Keep one record per file. Consumers enumerate `apps-list/{appId}/feedback/`; do not probe guessed ids.

---

## App analytics — emit signals for Reflection

`window.mobius.signal(name, payload?)` is the lightweight analytics hook every app should use. It feeds Reflection's nightly digest so the agent knows which apps the partner actually used, what errors hit, and where to focus improvement work. Calling it costs nothing at runtime: fire-and-forget, never throws, buffers briefly, then enters a dedicated offline telemetry queue. Signal batches do not coalesce, so simultaneous tabs do not overwrite one another. The queue retains the newest 500 events or 2 MiB per app and drops the oldest beyond that bound, so signals are guidance for Reflection—not an audit log or application state.

**Every app must emit at minimum:**

```jsx
// When the component mounts and data has loaded — lets Reflection count real opens
// (distinct from the platform's own app_open event, which fires on iframe load)
window.mobius.signal('app_ready', { item_count: items.length })

// When the user creates a record
window.mobius.signal('item_created', { type: 'note' })   // type = your domain noun

// When the user deletes a record
window.mobius.signal('item_deleted')

// In error boundaries and catch blocks — the message field is what Reflection reads
window.mobius.signal('error', { message: err.message, source: 'save' })
```

**Cron-driven apps** replace `item_created`/`item_deleted` with one signal per run:

```jsx
window.mobius.signal('cron_summary', { status: 'ok', items_fetched: 12 })
// or on failure:
window.mobius.signal('cron_summary', { status: 'error', message: err.message })
```

**Payload rules** (enforced by the runtime — violations are dropped silently, not thrown):
- `name`: short kebab-case string (`'app_ready'`, `'item_created'`, `'error'`).
- `payload`: flat object with primitive values only (string, number, boolean). Nested objects and arrays are dropped. No PII.

**No setup required.** `window.mobius.signal` is always available after `init()` — you don't need a token, a storage call, or any initialization. Just call it.

```jsx
// Minimal app_ready example — add to your top-level useEffect after loading data
const readySignalled = useRef(false)
useEffect(() => {
  window.mobius.storage.subscribe('items.json', (v) => {
    const items = v || []
    setItems(items)
    if (!readySignalled.current) {
      readySignalled.current = true
      window.mobius.signal('app_ready', { item_count: items.length })
    }
  })
}, [])
```

Signals land as app-attributed `app_signal` records in the platform activity stream. Each carries a stable client ID, its original `occurred_at` time, and a server-assigned ingestion time; Reflection deduplicates replayed IDs and uses the original time for its 24-hour window. Its nightly `per-app-digest.json` counts signal names and surfaces the last five semantic error messages (`last_5_errors`); apps do not need to read the raw stream.

**You don't have to catch everything yourself.** Uncaught errors — a thrown exception your code didn't handle, an unhandled promise rejection — are captured automatically: the app frame POSTs them to the platform, which records an `app_error` event that surfaces in the SAME digest as `app_errors_24h` + `recent_app_errors`. So `signal('error', …)` is for adding *semantic* context to a failure you DID catch (which operation, what the user was doing); the automatic capture is the safety net for the ones you didn't. Both reach Reflection.

---

## UI conventions stay in the base workflow

This advanced extension is always read alongside
`building-apps-quickstart.md`, which owns scoped stylesheets, theme tokens,
accessibility, touch targets, reduced motion, empty states, and the ban on
native dialogs. Shells, sheets, tabs and split panes come from `@mobius/ui`; for
a shape the kit does not have, such as chat, read only the matching structure in
`app-component-shapes.md`.

Do not copy the component catalog into this advanced runtime guide. Packaging,
storage, services, device access, agents, and navigation change how an app
runs; they do not create a second visual contract.

---

## Libraries

The canonical supported-import list lives in `backend/app/app_compile_contract.py`, with exact production versions pinned in `frontend/package.json`. Rolldown embeds React, `mobius-runtime`, and every package the app actually imports into one module. Production minification does not preserve `Function.name` or `Class.name`; use explicit labels and stable keys. This is load-bearing: the in-shell frame has an opaque origin and cannot make service-worker-controlled dependency requests.

**Use bare package specifiers:**

```jsx
import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
```

Never hardcode `/vendor/three@<version>/…`. The bare `'three'` specifier is compiled against the platform's pinned version, bundled with the app, and works from the opaque frame offline.

KaTeX needs its stylesheet and fonts beside the bundled package: link
`/vendor/katex/katex.min.css`. That unversioned path follows the platform's
pinned version; a versioned one such as `/vendor/katex@0.17.0/…` 404s after an
upgrade and formulas lose their layout. Unlike the bundled package, that link
is not guaranteed offline: the shell's service worker does not serve requests
made from inside the opaque app frame. An app that promises offline math can
render with KaTeX's `output: 'mathml'`, which uses the browser's own MathML and
needs no stylesheet, but Chromium browsers then ignore letter styles such as
`\mathbb`, `\mathbf` and `\mathcal` and draw no box for `\boxed` or strike
for `\cancel`, so check the formulas the app uses.

Do not make an offline-capable app depend on an absolute CDN import. A dynamic `https://esm.sh/...` import bypasses the app bundle, fails cold offline, and can strand the entire render path. If a package is not in the supported list, it needs a deliberate platform change (see `mobius-development.md`); do not work around it with a CDN import in an offline-capable app. Keep the browser-level module under the parent broker's 8 MiB transfer cap.

Online-only apps may still use an explicit `https://esm.sh/<package>@<exact version>` dynamic import when the tradeoff is intentional, but it is never part of the offline guarantee and must have a visible failure state.

---

## Offline-capable apps (opt-in)

Offline support is an app-level product choice, not a requirement. Möbius supplies the generic primitives: an isolated read-through cache and durable write queue per app, read-your-writes for ordinary reads, connectivity state and queue drain after reconnect, complete/incomplete listing status, authoritative value/version pairs, bounded intent retention with conflict replay, and host loading/error boundaries. The app owns its data model and product policy: which data to warm, whether partial data is safe to show or act on, how domain edits merge (the [offline conflict contract](#offline-conflict-contract) above), its conflict and recovery UI, and whether offline use is worth promising at all. Keep domain merge rules in the app; never add app-specific sync to the platform or a second cache/queue beside `window.mobius.storage`.

Storage already works offline via `window.mobius.storage` (above), and the shell caches every in-shell app's frame + self-contained module after an online open. `offline_capable: true` is the separate promise that the app's standalone PWA surface and product behavior work through a cold offline reload. Set it in `mobius.json` only after the verification below passes for every surface the app claims to support; `apply_app.py` applies it with the accepted source revision. Packaged nested documents under `/app-embeds/` have no recursive offline guarantee yet, so an app that depends on them stays online-only.

A network-dependent app marked offline-capable can reopen into stale or empty state and look broken. Keep the flag false unless the product promise is real.

Separately, and automatically for EVERY app (no flag), the shell's service worker keeps an installed PWA out of the browser's native "no internet" page: a non-offline-capable app shows a branded offline screen when opened offline, never browser chrome. So the flag is the difference between "the real app runs offline" (set it) and "a branded you're-offline screen" (the automatic default) — neither ever drops to the browser error page.

**Verify behavior, not the flag.** For each claimed surface (workspace and standalone):

1. Open online and warm every required code and data path.
2. Go fully offline (page, frame, and service-worker network paths) and reload.
3. Confirm complete cached views stay intact and incomplete reads never erase prior state.
4. Make offline writes, reload, and confirm they remain visible and queued.
5. Reconnect and wait for actual server synchronization.
6. Introduce a disjoint remote edit and confirm recovery keeps the remote change and every retained local intent, including after a frame remount and under reversed async completion order.

Browser automation covers workspace and standalone documents, frames, and the service worker; OS-installed-PWA launch and device install UI remain device-only and must not be implied by a browser pass.

---

## Fetching external URLs

Mini-apps cannot fetch external URLs directly (CORS). Use the proxy:

```jsx
const res = await fetch(`/api/proxy?url=${encodeURIComponent(url)}`, {
  headers: { Authorization: `Bearer ${token}` },
})
```

The proxy is GET-only, requires the bearer in the header (never a query
parameter), and truncates bodies at 2,097,152 bytes. GET follows up to five
redirect hops, validating each destination against SSRF rules rather than
returning upstream 3xx responses as-is. Request small renditions,
not full-resolution media: add `&w=<pixels>` (16–1600; about twice the
displayed CSS width) and a PNG, JPEG, WebP or GIF wider than that comes back as
a smaller WebP, while anything else is returned unchanged. A cross-origin
`<img src>` cannot attach the bearer,
so fetch through the proxy and convert the result to a `data:` URL before
rendering it; the bundled CSP allows `data:` images but not blob object URLs.
Use `Promise.allSettled` for multi-provider searches and always keep a static
deep-link fallback so one provider failure cannot blank the app.

A non-self external resource referenced at load time — a Google Fonts `<link>`/`@import`, any off-origin CDN script or stylesheet — can do worse than fail silently under the `default-src 'self'` CSP: it can HANG the in-app browser so the page never finishes loading and the whole app goes non-interactive (taps and anchors dead, "loading timeout"). So when the owner reports BOTH "X doesn't work" AND "loading timeout" in the same breath, treat the hang as the primary signal and grep the app for off-origin references first — it is not a scroll/offset bug. Vendor the font/asset same-origin or drop it; bundle fonts as a `@font-face` over a self-hosted file, never a CDN link.

## Clipboard — use `window.mobius.clipboard`, never raw `navigator.clipboard`

The opaque app frame is delegated `clipboard-write`, but the async Clipboard API
still needs an active user gesture and is unavailable in some engines/PWA
webviews, so a bare `navigator.clipboard.writeText(...)` fails silently for a lot
of users. Use the runtime helper, which keeps the synchronous attempt inside the
tap and lets the attributed trusted host try when the opaque frame cannot:

```jsx
async function onCopy() {
  // Call it directly inside the click handler (the gesture must still be live).
  const ok = await window.mobius.clipboard.writeText(text)
  if (ok) setCopied(true)
  else {
    // Rare: both paths failed. Select the visible text so a keystroke copies it.
    selectVisibleText()
    setHint('Selected — press ⌘/Ctrl+C.')
  }
}
```

It returns a boolean (never throws): `true` means copied, `false` means both
paths failed. Keep a select-the-text-and-prompt fallback for the `false` case,
and make the copyable element `user-select: all` so long-press/tap-to-select
works on touch. Do not add `allow-same-origin` or an app-specific parent bridge
to reach the clipboard; the shared helper already owns the attributed host
fallback.

## Sharing — `navigator.share` from a tap

App frames in the shell, standalone, and public-link hosts, and web-service
apps, are delegated `web-share`, so a Share button calls the ordinary Web Share
API. The browser requires a live user gesture and shows its own share sheet.
Many desktop browsers have no `navigator.share`, so feature-detect it and keep
the clipboard as the fallback. A dismissed sheet rejects with `AbortError`;
treat that as a cancel, not a failure:

```jsx
async function onShare() {
  if (!navigator.share) return onCopy() // the clipboard path above
  try {
    await navigator.share({ title, text, url })
  } catch (err) {
    if (err.name !== 'AbortError') onCopy()
  }
}
```

Before sharing files, check `navigator.canShare?.({ files })`.

## Owner confirmation — `window.mobius.ownerGrant.request`

A few actions must be the owner's own decision, not just something the app's
token is allowed to do (merging or reviewing a pull request on GitHub). Ask the
shell to confirm it first, then repeat your normal request unchanged:

```js
// Feature-detect: older shells do not have it.
if (typeof window.mobius.ownerGrant?.request === 'function') {
  // The platform's action id, the route's path parameters (besides your app
  // id) as a flat object of strings, and the exact JSON body you will send.
  const confirmed = await window.mobius.ownerGrant.request(
    'merge', {}, { repo: 'owner/name', number: 123, head_sha: sha, method: 'squash' })
  if (!confirmed) return // the owner cancelled
}
await publicWrite(...) // the same request as always
```

The action ids are `merge`, `open_for_review`, `back_to_draft`, `close`,
`ask_rereview`, `ask_approval`, `verdict` and `repair` (scope `{run_id}`),
`follow` (scope `{record_id}`), `respond_post`, `publish` (scope
`{record_id}`: a send, Ready or update of a pull request under the owner's
account), `assign_review`, `connection` (body `{connection}`, for an
optional connection), and `store` (publishing in the Store and every
private-share change, for an app holding `manage_apps` and `github_access`;
always required, and advertised as `capabilities.store_confirm` in
`GET /api/community/github-status`). A `store` body is `{operation, ...}`
with exactly that operation's fields: `publish` `{app_id, repository_name}`,
`list` `{revision}` (the whole body the listing request sends), `withdraw`
`{listing_id}` (the listing's Store id), `share` `{app_id}` and optionally
`repository_name` and `login` (the person it also invites), `invite` and
`remove` `{app_id, login}`, `stop` `{app_id}`, `accept` and `decline`
`{invite_id}`, and `leave` `{repository}`. The shell draws its own sheet outside your frame, and the server
writes its words from what it knows, so pass identifiers, never text for the
owner to read. The promise resolves `true` once the owner tapped Confirm,
`false` if they cancelled or the frame was hidden, and rejects with the
platform's own sentence in `error.message` (and `error.code`) when the action
cannot go ahead, or when this tab's shell is too old to answer (it never
acknowledges the request, and the promise rejects after a few seconds): show
that sentence rather than your own. The server does not check the action's own
rules when it describes it, so the route may still refuse after the owner
confirmed.

You never receive a grant. It lives briefly on the server (120 seconds), bound
to your app and that exact request, and one request spends it: send the request
as you normally would. A request the route then refuses has already spent it,
so the owner confirms again.

Every app token is refused `403 owner_grant_required` at a guarded route unless
a matching grant exists, whatever its manifest declares; only the owner's own
session needs none. No manifest permission is needed to ask, and asking adds no
permission row to the owner's first-open consent. For GitHub review and merge
flows the platform advertises support as `owner_confirm: true` in the
`capabilities` of the review-presets response, and `publish_confirm: true` once
sending, Ready, updating and assigning need the sheet; use the sheet when that
key and the function above are present. An app version that cannot work without
publishing confirmation can list `publish_confirm` in its manifest's `requires`,
so an older Möbius refuses it instead of installing it.

## Using one of the owner's devices — `permissions.use_devices`

An app that shows or controls something on a computer paired in Settings ›
Devices (a program running there, its files, a home server) declares
`"permissions": {"use_devices": true}` and a private `service`. Local and Store
apps may both declare it. Never give a job or a page the owner's token for this.

1. **Choose.** `GET /api/apps/{appId}/devices` answers `{devices: [{device, name,
   platform, online, allowed}]}`. Let the owner pick one.
2. **Allow.** Ask the shell, then repeat the request:

   ```js
   const body = { device }
   if (await window.mobius.ownerGrant.request('device', {}, body)) {
     await fetch(`/api/apps/${appId}/devices`, { method: 'POST', headers, body: JSON.stringify(body) })
   }
   ```

   `DELETE` with the same body withdraws it, with no confirmation. Offer that.
3. **Run, from the service only.** With its `APP_TOKEN`, `POST
   $API_BASE_URL/api/connect/hosts/{device}/exec` with `{cmd}` or `{script,
   shell}`, plus `cwd` and `timeout` (seconds). It answers `{stdout, stderr,
   exit_code, outcome}`. `403 device_not_allowed` means step 2 is missing.
   A service request is ended after 15 seconds while its command carries on, so
   keep a command you wait for well under that. For anything longer, use
   `stream: true` with your own `request_id`, as below, so you can follow or
   cancel it and a retry never runs it twice.

Keep the service's routes narrow ("send this message", "read this chat"): the
page must never be able to pass a command, a path or a script. Pass its values
as data (JSON, base64), never spliced into shell text.

**Live views: start one command and follow it.** Connect keeps every command's
output, so do not poll by running a command every few seconds. Start one with
`stream: true`, your own `request_id` (16-64 hex characters) and a `timeout` of
a few minutes, let the script print one JSON line per change, and have the page
ask the service for `GET …/commands/{request_id}/output?after={next}`. Stop it
with `POST …/commands/{request_id}/cancel` when the app is hidden. Private
service requests run one at a time per app, so keep each short and leave `wait`
at 0.

## Phone location tracking

The Möbius phone app can record the device's location, including in the
background. An app controls that recording with the `location.tracking`
capability and reads what was recorded with the `location_history_read`
server permission:

```json
"permissions": { "location_history_read": true },
"capabilities": {
  "location.tracking": { "version": 1, "reason": "Record your walks." }
}
```

```js
const caps = window.mobius.capabilities
const state = await caps.invoke('location.tracking', { operation: 'get' })
// state: { available, enabled, status, options: { interval, distance, background } }
if (state.available) {
  await caps.invoke('location.tracking', { operation: 'start' })
  await caps.invoke('location.tracking', {
    operation: 'set-options', options: { interval: 60000 }, // ms between fixes
  })
}
const res = await fetch('/api/location/positions?limit=1000', {
  headers: { Authorization: `Bearer ${token}` },
})
const { positions } = await res.json() // newest first, at most 5000
```

`available` is `true` only inside the phone app, where `enabled` and
`options` describe that phone. Elsewhere `get` reports what the owner's phones
last told the server (`enabled` when any phone is tracking, with that phone's
`options`, and `status: null`), and `start`, `stop`, and `set-options` reject
with code `unavailable`, so show the state read-only there. `status` is the phone's
answer: `started`, `denied`, `disabled`, `unavailable`, or `stopped`; explain
`denied` and `disabled` to the owner. If the phone cannot confirm that it
stopped, `stop` rejects with code `stop_failed` and tracking stays on; say so
rather than showing it off. Tracking keeps running after the owner
leaves your app, until it is stopped, the phone app is closed, or the owner
signs out; signing out also erases positions the phone had not uploaded yet.

## Priced calls paid with credits

The owner, or an installed Store app with accepted `credits_manage` consent
(including frames), pairs this Möbius with a credits service using
`POST /api/identity/credits/pair` `{operator_url, key}`; a Settings connect
control is planned. Pairing and the other wallet writes take the owner's own
input or that accepted grant: never a shared-browser guest, an agent, or an
app token an agent minted.

`credits_manage` works only for installed Store apps with accepted owner
consent. An owner-built local app never gets it, even if its `mobius.json`
declares it: its account requests receive 403. A local app may still pay with
`spend_credits` (below): it needs no standing grant, because every charge
waits for the owner's Pay. It may also check a charge (below). A delegated
helper cannot spend credits, including through an otherwise approved app
service.

An app can charge for one of its actions, unless the credits service has its
creator market off: then credits pay only for Möbius models, and every new
charge answers 403 `creator_market_disabled` before the owner is asked. Read
`creator_market_enabled` in `GET /api/identity/credits/purchase-terms` before
you offer to build a paid action, and say so when it is `false`. The creator
publishes the price once from their own Möbius with
`PUT /api/identity/credits/prices/<app>/<action>` `{price_micro}`. Amounts are
millionths of the paired ledger's currency, and 1,000 of them show as one
credit, so 1,000,000 micro is 1,000 credits: $1 where the ledger is in dollars.
Another owner's copy pays for each call from its **own service**, never its frame. Its manifest lists every `"<seller>/<app>"` it pays
for, which the owner sees at install, and a charge to anything else is refused
with `seller_not_allowed`: `"permissions": { "spend_credits": ["ana/prompts"] }`.

```js
const res = await fetch(`${process.env.API_BASE_URL}/api/identity/credits/charges`, {
  method: 'POST',
  headers: { Authorization: `Bearer ${process.env.APP_TOKEN}`, 'Content-Type': 'application/json' },
  body: JSON.stringify({ seller: 'ana', app: 'prompts', action: 'run',
    idempotency_key: runId, max_price_micro: shownPrice }),
})
```

Read the price first (`GET /api/identity/credits/prices/<seller>?app_slug=<app>`;
`spend_credits` covers this read). Its answer carries `currency`, the paired
ledger's lowercase ISO code such as `"usd"`, next to `prices`. Show the price
in credits, as the Pay sheet does (`price_micro / 1000`: 400,000 micro is "400
credits", never "0.40 credits"), and send it as `max_price_micro`; a higher current
price refuses with `price_changed`. Reuse one `idempotency_key` per call so a
retry never pays twice. An upstream 5xx,
transport failure or unreadable receipt answers 503 `charge_outcome_unknown`:
the service may still have charged. Retry with the same key, never a new one;
the client never retries automatically. Do the paid work only after a 200,
and explain each refusal by its `detail.code`: `not_paired`
(the owner has not connected credits yet), `insufficient_credits`, `price_changed`,
`price_not_found`, `price_unreadable` (the creator's price could not be read;
nothing was asked or charged), `currency_unreadable` (502 from the price read
or a charge: the ledger's currency could not be read, so nothing was asked or
charged), `key_spend_cap`, or `key_refused` / `invalid_api_key`
(the credits service refused the key; the owner needs to pair again).
The key is scoped to your app, so another app's identical key never replays
your charge. For an unpackaged app the scope is one installation. Keep
the same key after a package ID is assigned: Möbius checks for a payment
made by that installation before it became a package. After reinstall, a
prior installation's use of that key can block payment without returning a
receipt. Stop and check the wallet rather than starting over. Completed
package purchases also keep a local duplicate-payment record after removal.
Use the original credits connection for retries, even after reinstall.
A later refusal does not establish that the first charge failed. Never
replace the key. Even after a restart,
a matching paid call can return its receipt without a new Pay prompt,
including when you pay by handle. If the call was paid by the stable
release (`legacy_payment_unverified`), nothing is charged and no receipt is
returned: stop and tell the owner to check the wallet. Do not retry under a
new key or deliver paid work. A credits
service too old to look up bookings answers 409 `credits_service_outdated` for
every checkout (nothing was asked or charged). After the owner reconnects their wallet, keep
retrying the same key: a recorded payment returns its receipt, and 409
`pairing_changed` means it is not in the connected wallet. An overlapping
retry may also answer 503 `charge_outcome_unknown`: keep the same key.
For both handle and listing payments, a replay of a fully or partly
refunded charge answers 409 `charge_reversed`. Do not deliver paid work.

Every charge waits for the owner. The first request answers 409
`confirmation_required` while Möbius shows the owner who is paid, for what and
the price. Pay authorizes at most that quote and only on the credits connection
that supplied it. Retry the same charge with the same key every few seconds. It
answers 200 on verified payment. If they cancel before dispatch, stop on
403 `payment_declined`. Cancel on a retry stops another dispatch but can't
undo an earlier one. Check again with the same key: a late charge can still
return 200, a refund 409 `charge_reversed`, and an uncertain outcome 503
`charge_outcome_unknown`. Never treat that uncertainty as a decline. Payments come
from credits only; a `method` other than `"credits"` answers 422
`payment_method_unsupported`. At most five of your app's payments wait at
once; another answers 429 `too_many_payments_waiting`. The `*` in a
`"*/<app>"` grant means any creator of that app; it is never itself a seller.

A 200 answer tells your app only about its own charge — the
`charge_id`, the amount charged, and `replayed` when the service replayed an
earlier identical call — never the owner's balance. A refusal keeps only its
`code`, `message` and the figures about your call (`required_micro`,
`price_micro`, `max_price_micro`), never the owner's balance or spend cap.

When the owner's Möbius has listing-bound Pay on (`credits_listing_binding`),
send the `listing_id` from the price you showed along with the charge, and
name each creator in `spend_credits` as
`"seller:<authority>.<seller_ref>/<app>"` (or keep `"*/<app>"`): a handle
alone no longer pays. `seller_ref` is the creator's credits account id and
`<authority>` the first 32 hex digits of the SHA-256 of the credits service
address (lowercase scheme and host, no default port, no trailing slash). A
charge without `listing_id` then answers only a charge already booked under
its key, so a retry whose answer was lost still learns it was paid, and
otherwise 409 `listing_required`; outside that mode a `listing_id` answers 409
`stable_listing_unavailable`. A retry with `listing_id` after Möbius restarted
likewise answers the charge already booked for that listing under its key,
even once the listing is withdrawn, without asking the owner again. A booking
the service has since reversed answers 409 `charge_reversed`: do not unlock,
and buy again only with a new key. If that lookup cannot tell, the charge
answers 503 `charge_outcome_unknown` as above: keep the checkout pending and
retry with the same key.

A marketplace that unlocks an item for a buyer on another Möbius checks the
charge id that buyer's Möbius reports before unlocking:
`GET /api/identity/credits/charges/<charge_id>` answers who paid, for which
`{app, action}`, and how much. It needs its own read-only permission, listing
the owner's priced apps whose sales it checks:
`"permissions": { "check_credits_charges": ["prompts"] }`, one consent row
that moves no money. Only the app's own service may ask, on either lane (the
public lane is where a visitor says they paid), and it sees only a charge that
paid this owner for one of those apps: any other, including the owner's own
purchases, answers 404 `charge_not_found`. A local app may use it too, since
it reads only the owner's own sales. Unlock only the item that charge's
`action` names, only when its `status` is `"charged"`, and record each charge
id once so one payment never unlocks twice. A refund or lost dispute of the
card payment behind a charge, or the service operator's reversal, makes it
`"partially_reversed"` or `"reversed"`, with `reversed_micro` of its
`amount_micro` given back to the buyer, and a refund that later fails lowers
`reversed_micro` again. Nothing tells your app when that happens: a reversal
after you unlocked an item shows only if you read the receipt again. Each check
is a call to the credits service under this installation's key, so check a
visitor's claim once and keep the answer rather than asking again on every
visit.

Showing the owner's balance or history, buying credits, publishing prices or
moving earnings is a separate critical grant, `"credits_manage": true`.
`identity_manage` does not include it, and only a Store app can hold it. An
app with it keeps seeing the balance in a charge answer.

## Managed-app update events

Shell-mounted apps whose reviewed contract grants `data.manage_apps === true` receive each completed update, uninstall or permanent erase, and recovery synchronously as `{type: 'moebius:managed-app-event', event: {type: 'app_updated' | 'app_deleted' | 'app_recovered', appId}}` through `window`'s `message` event, with a string `appId`; check `event.source === window.parent` before consuming it.
Events are not replayed, and standalone app pages do not receive them, so retain the ordinary initial load and refresh fallback.

## Host capabilities (microphone and future device/browser access)

Shell-mounted mini-apps have an opaque origin by design, so some origin-bound
browser APIs cannot run directly. Do not add `allow-same-origin` or invent a
feature-specific parent-message bridge. Declare a versioned capability in
`mobius.json`, then use the single runtime broker:

```json
"capabilities": {
  "media.microphone.capture": {
    "version": 1,
    "reason": "Record a custom drum pad.",
    "limits": { "max_duration_ms": 8000 }
  }
}
```

```js
const caps = window.mobius.capabilities
if (!caps.available('media.microphone.capture', 1)) {
  throw new Error('Microphone recording is unavailable.')
}

const recording = caps.open('media.microphone.capture', {
  maxDurationMs: 8000, // cannot exceed the reviewed manifest ceiling
})
const unlisten = recording.on('level', drawMeter) // 0–1 peak
await recording.ready

// Safe even while the browser permission prompt is pending:
const resultPromise = recording.finish() // save captured samples
// recording.cancel()                     // reject with AbortError

const { samples, sampleRate } = await resultPromise
unlisten()
```

Every future host feature uses this same session shape: `ready`, `result`,
`on(event)`, `control(action)`, `finish()`, and `cancel()`. One-shot operations
can use `capabilities.invoke(name, input, {signal})`. The shell binds requests
to the exact visible frame, enforces the reviewed name/version/limits, and
cleans sessions up on navigation. Never probe or fall back to the blocked
browser API from the opaque frame. The complete contract lives in the platform
`CAPABILITIES.md`.

For a small JSON value that should stay only in this browser profile, declare
`device.storage` rather than adding a custom parent-message bridge:

```json
"capabilities": {
  "device.storage": {
    "version": 1,
    "reason": "Remember this visitor's choices on this device.",
    "limits": { "max_bytes": 65536 }
  }
}
```

```js
await window.mobius.capabilities.invoke('device.storage', {
  operation: 'set', key: 'preferences', value: preferences,
})
const preferences = await window.mobius.capabilities.invoke('device.storage', {
  operation: 'get', key: 'preferences',
})
```

The same capability works in the signed-in shell and in a hosted public app.
It is device-local, best-effort, and partitioned by app installation; use
`window.mobius.storage` for durable owner data or public server-side state.

When a provider's terms require that requests and media loads come straight
from the person's device (not through your service), declare the exact sites
with `network.direct`. The frame may then load images from and `fetch` those
origins; scripts never widen. Prefer a service proxy whenever terms allow it,
since every listed site sees the viewer's device address:

```json
"capabilities": {
  "network.direct": {
    "version": 1,
    "reason": "Search and show GIFs from KLIPY.",
    "origins": ["https://api.klipy.com", "https://static.klipy.com"]
  }
}
```

For live voice, video or screen sharing between people the app connects,
declare `media.call`: the shell owns devices, connections and painted video,
and the app relays `signal` payloads and steers `volume` and `tiles`. The
call starts, and each of the microphone, camera and screen first turns on,
only after the owner presses Start or Allow on the shell's own prompt (once
per device per call; muting and unmuting after that is free), so show a
waiting state and handle `denied` and `retry_later` refusals. Name any STUN
or TURN servers in the declaration's `origins` (for example
`"origins": ["stun:stun.l.google.com:19302"]`); the call may use no other,
and the owner reviews them. `connect` a
peer before relaying its signals, and keep the top centre of the screen clear
for that prompt and the shell's call indicator with End. The `media.call`
section of the platform `CAPABILITIES.md` has the contract.

To let the owner answer a question or approval that one of their chats is
waiting on without leaving your app, declare `chat.owner-requests.answer`
(`{"version": 1, "reason": "..."}`) and call it from the tap itself:

```js
button.onclick = async () => {
  const { outcome } = await window.mobius.capabilities.invoke('chat.owner-requests.answer', {
    chatId, requestId, revision, // the request's exact id and revision, as the chat shows it
    suggested: 'Merge',          // optional: an option label to mark as your suggestion
  })
  // 'answered' | 'dismissed' | 'stale' | 'not_found' | 'refused'
}
```

The shell shows that chat's own card in a sheet over your app and only the
owner's tap there answers, with their own session; your app never answers,
never sees the answer, and gets only the outcome. `suggested` only tags that
option; nothing is picked for the owner. A restart or secret request resolves
`refused` (open the chat instead), a request no longer open `not_found`, and a
changed `revision` shows the current wording without your suggestion. Outside
the owner's own shell it rejects with `error.code` `unavailable`, and without
a live tap with `denied`. "Answering a chat's request from an app" in the
platform `CAPABILITIES.md` has the contract.

## Local zoom surfaces

The Möbius shell keeps its toolbar, drawer, chat, and app frame at one stable
page scale on touch devices. An app that genuinely needs zoom—a map, image,
canvas, diagram, or document—owns it **inside that specific surface**:

- put `touch-action: none` on the zoomable content surface, not on the app root;
- use Pointer Events to track a two-pointer distance and transform only the
  content inside that surface;
- keep surrounding controls and ordinary reading regions on native pan/tap
  behavior;
- provide visible zoom-in, zoom-out, and reset controls (plus keyboard
  equivalents where relevant), so pinch is never the only way to enlarge
  content.

Do not add `user-scalable=no` or a maximum scale to the app frame, and do not
try to zoom the parent document. The shared frame intentionally leaves that
policy out: each app decides whether it needs a local zoom interaction, while
the shell chrome remains fixed.

---

## Agent-powered mini-apps

Apps that need agent assistance embed the real shell chat with one call —
`window.mobius.chat(...)` owns the whole lifecycle, so do NOT hand-roll the
`POST /api/app-chats` create, the `PATCH` prompt update, or the chat-id
persistence yourself:

Security contract: the app frame and nested chat frame are opaque. The nested
document navigates to the exact inert `/shell/embed/chat` route with no chat id
or bearer in its URL and stays blank until the app runtime transfers a one-use
server grant in memory. The child exchanges that grant for a short-lived,
exact-chat `participant` session; it never receives the owner JWT or stores its
session in localStorage. `event.origin === "null"`, source/window identity,
instance ids and handshakes are routing guards, never authorization. Keep using
this helper so reads, send/SSE, picker, uploads/media, context callbacks,
remounts and completion events stay on the scoped principal.

```jsx
const mountRef = useRef(null)
useEffect(() => {
  const mount = mountRef.current
  if (!mount) return
  let handle
  let disposed = false
  window.mobius.chat({
    mount,
    persist: 'chat_id.json',   // create the app-chat ONCE, save its id here, reuse it forever
    scope: 'workout-session:session-123', // optional: list/switch/new chats in this app-defined group
    scopeLabel: 'Workout Jul 11', // optional label for the scoped chat picker
    systemPrompt,              // shapes the chat on create + re-applies on resume
    picker: false,             // hide the provider/effort picker inside the app sheet
    guidance: 'Ask the agent how to work with this project.', // optional empty-state context
    onTurnDone: () => refresh(),   // a turn finished — reload app state
  }).then((h) => { if (disposed) h.destroy(); else handle = h })
  return () => { disposed = true; handle?.destroy() }
}, [/* stable deps */])
// ...
<div ref={mountRef} style={S.chatMount} />
```

- `persist` makes the helper create the chat the first time and **reuse the same
  one** on every later mount (PATCHing `systemPrompt` on resume) — the persistent
  transcript the user expects. Omit it only for a throwaway chat.
- `scope` gives the embed a compact chat picker plus a new-chat button for that
  app-defined group. Pair it with a scope-specific `persist` key when the app
  wants one remembered chat per domain object, such as one chat per workout
  session.
- `picker: false` hides the normal model and effort controls. If the server
  requires a fresh app model choice, the embedded chat offers only that
  provider's models. The draft stays editable until the user sends it again.
- **A chat's provider is create-only.** The helper's resume PATCH deliberately
  omits provider changes. Give each provider its own persist key (for example,
  `chat_codex.json` and `chat_claude.json`) and remount on selection rather than
  trying to switch one persisted transcript between providers.
- `onReady` / `onTurnDone` / `onMessageSent` / `onError` are wired before the
  embed mounts, so they never miss an event. `onTurnDone` is where you refresh.
- `guidance` is one short app-authored instruction in an empty embedded chat.
  It takes precedence over legacy `quickActions` when both are present. When
  the useful instruction changes with app state, keep the returned handle and
  call `handle.setGuidance(nextText)`; this updates the mounted chat in place
  without losing its transcript, composer, or streaming turn. Passing an empty
  string clears it. The runtime trims and bounds the text.

  ```jsx
  const chatHandleRef = useRef(null)
  useEffect(() => {
    chatHandleRef.current?.setGuidance(guidance)
  }, [guidance])
  ```

  Set `chatHandleRef.current` when the mount promise resolves and clear it
  before destroying that same handle. The helper safely carries the latest
  pre-ready update through authorization, so app state does not need to wait
  for `onReady`.
- **Viewer variant:** to display an EXISTING chat owned by this app (including a
  same-app cron-attributed daily chat resolved from a `meta.json`), pass an explicit
  `chatId` and no `persist` — the helper just mounts it read-through.
  `GET /api/app-chats` lists this app's chats; each entry's `running` says a
  turn is live and `awaiting_owner` says the chat waits on its owner (a question
  is open for them, including one the owner set aside with "Not now"), so a
  list can show status without reading transcripts and a job can keep a chat
  alive while it is asked. `needs_owner` says the owner is being asked right
  now: false once they set the question aside. Show a "needs you" badge from
  `needs_owner`; decide a chat's lifecycle from `awaiting_owner`.
- Keep the chat as the interaction surface; it gives the user a persistent
  transcript, normal agent tooling, and follow-up questions in one place.

### What the app's agents can reach — `agent`

Declare one access scope for every agent the app starts. The owner sees it in
the app's permission popup, and Möbius enforces it outside the agent:

```json
"agent": {
  "scope": "edit",
  "allow_tools": ["web"],
  "reason": "Builds and edits the sites you make here."
}
```

| Scope | The app's files and data | Use it for |
|---|---|---|
| `tools` | none (an empty folder) | work done only through its tools, with no private data |
| `read` | read | summaries, insights, answers |
| `edit` | read and change | building and editing the app's own work |
| `admin` | everything the owner can do | trusted apps that manage Möbius |

- Every agent keeps its AI program's own tools (shell, reading and editing
  files, planning), which work inside its room. `allow_tools` adds Möbius
  tools that reach beyond the room:
  - `web`: search the web and open public pages;
  - `notify`: send the owner push notifications;
  - `ask`: ask the owner a question or for approval before a key step with
    `owner_input` (the request is shown when the turn ends; the answer starts
    the next);
  - `screenshot`: see this app's own screens; Möbius opens the app's page as
    the owner, outside the room;
  - `helpers`: start helper agents; they run in a room with the same scope
    and tools, never more;
  - `keys`: use the keys the owner lets this app use, on the sites approved
    for it, through `$API_BASE_URL/api/keys/use/<key>/<host>/<path>` with
    `$AGENT_TOKEN`; the agent never sees a value and cannot ask for a new key
    (the app asks from its own window);
  - `<app>.<tool>`: one tool another installed app offers agents, such as
    `memory.search`.

  `web` and `keys` may be declared for any scope. Beside private data (the
  app's files, its screens or another app's tool) the popup tells the owner
  that app data may reach the web, or the sites approved for the app's keys.
- `reason` is the app's own reason, 1–80 characters. The popup shows it beside
  the platform's own description of what the scope grants.
- Tools, Read and Edit agents run in a room the kernel locks: their folder is
  the app's storage directory (`APP_STORAGE_DIR`), the app's stored data is
  reachable with `$AGENT_TOKEN` at `$API_BASE_URL/api/storage/apps/<id>/`, and
  everything else (other apps, the owner's accounts, the internet) is refused
  with a short reason. They run on Claude, Codex or Möbius models.
- `admin` omits `allow_tools`: its agents keep full access, as do apps that
  declare no scope. Prefer the narrowest scope that does the job; Admin is
  shown to the owner as full access to their Möbius.
- App chats never get the owner's MCP connections (Gmail, Calendar, Drive)
  unless an `admin` declaration names them:
  `"connections": ["google/calendar"]` (each `<manager>/<service>`; Google's
  are `google/gmail`, `google/calendar` and `google/drive`). Its chats, and
  their helpers, then get only those, while a chat started with a confined
  `agent_access` scope gets none. A Store app asks the owner for them, and again
  when an update adds one. A Möbius older than this field refuses the
  manifest.
- **Ask for a connection when a feature needs it.** A connection only one
  optional feature uses (email from a chat bridge, meetings) belongs in
  `"optional_connections": ["google/gmail"]` beside `connections`, never in
  both. It is not in the first-open popup, never pauses the app, and its chats
  get it only once the owner allows it, typically on the app's own
  integrations or settings screen:
  1. `GET /api/apps/<id>/connections` (the app's token) lists each with
     `allowed`, `connected` (set up in Möbius at all), `managed_in` and
     `settings_section` (for "Connect it in Settings › Google").
  2. To turn one on, ask the shell:
     `window.mobius.ownerGrant.request('connection', {}, {connection: 'google/gmail'})`
     (see Owner confirmation below), then
     `POST /api/apps/<id>/connections` with that same body. Without the
     owner's tap it is refused `403 owner_grant_required`, whatever the
     manifest says. The tap is good only for the state it was given in:
     after the connection is turned off, or the app's access is taken back
     and accepted again, ask again (an old tap is refused the same way).
  3. `DELETE /api/apps/<id>/connections` with the body turns it off without
     asking. It ends at once: running agent turns lose the connection and
     those that had it stop.
  A Store update carries each answer on its own: one that moves a connection
  from `connections` to `optional_connections` keeps the owner's earlier yes,
  and one that moves a connection the owner turned off back to `connections`
  asks the owner again. Revoking the app's access or reinstalling it forgets
  every answer. A Möbius older than this
  field refuses the manifest.
- **Email from an app's chat waits for the owner.** With `google/gmail`, an
  app's agents (helpers included) can send only a saved draft: `create_draft`,
  then `send_message` with its `draftId`. Möbius shows the owner that
  draft on a card in the chat, says when something must be checked in Gmail, and
  sends it only if they allow it and it has not changed since; without an answer
  in 5 minutes nothing is sent. The owner answers in their own Möbius: the card
  refuses an answer from the app or from the chat embedded in it, so link to
  the chat. `reply`, `forward` and an email written straight into
  `send_message` are refused.
  `GET /api/apps/<id>/connections` says so with `asks_before_sending: true`; an
  app that promises this approval must keep email off where the field is
  missing (an older Möbius). This holds for the chat's own Gmail tools; an
  agent with full access works as the owner on their Möbius in every other way,
  so give such chats only to people the owner trusts with that.
- An update that adds reach (Read to Edit, a new tool) asks the owner again;
  one that narrows asks nothing. Removing an accepted scope counts as asking
  for full access. The older `agent_role` field is refused, never ignored.
- **One chat with less reach.** `POST /api/app-chats` and
  `POST /api/app-chats/start` take an optional
  `agent_access: {"scope": "tools|read|edit", "allow_tools": [...]}` that
  confines that one chat, and its helpers, to less than the app's own scope.
  An app with several kinds of requester uses it, for example a chat bridge
  giving a colleague web access only while the owner's threads keep Admin.
  It may only narrow what the owner accepted (otherwise 422), it is fixed when
  the chat is created, and a reused scope asked for different access answers
  409 `access_mismatch`. Use a new scope for new access: a narrower agent
  never inherits a wider chat's transcript.
- **One chat with fewer connections.** An `admin` app may instead pass
  `agent_access: {"connections": ["google/calendar"]}`: the chat keeps the
  app's own access but gets only the named connections, each only while it is
  declared and (when optional) allowed, and never any other. For example, a
  chat bridge gives Gmail only to the people the owner chose. Name only
  connections from `connections` or `optional_connections` (otherwise 422);
  `[]` gives the chat none. A confined app cannot name any. Start it in the two
  steps below and check that the response echoes `connections`.
- **Start a confined chat in two steps.** A Möbius older than this feature
  ignores `agent_access` and runs the chat with the app's own access, and an
  app can be installed on any Möbius version. So `/start` with
  `agent_access` alone would send the first turn at full access there. This
  sequence is required whenever the app may run on an older Möbius:
  1. `POST /api/app-chats` with the `scope` and `agent_access`, and no message.
  2. Check that the response's `agent_access` has the `scope` (or
     `connections`) you asked for.
     **If it is missing or `null`, do not send the turn**: this Möbius cannot
     confine the chat. Tell the requester it needs a Möbius update; never fall
     back to an unconfined chat.
  3. `POST /api/app-chats/start` with the same `scope`, `agent_access` and the
     first message. It sends the turn into that chat and echoes its
     `agent_access` too.

---

## Pausing work while the app is hidden

The shell keeps recently used apps loaded but hidden so switching back is
instant. While an app is hidden, its frame reads as a hidden page the standard
way (`document.hidden`, `document.visibilityState`, and `visibilitychange` on
the way out and back), so engines and libraries that follow the Page Visibility
API pause themselves. The frame also pauses the app's sound: it suspends every
Web Audio context and pauses playing `<audio>`/`<video>` elements — including
media that begins on its own while hidden, such as autoplay or a clip that was
still loading — holds any `resume()` or `play()` the app calls while hidden, and
on return resumes exactly what it paused, never what the app paused itself (nor
an element the app removed from the page while hidden). A held `resume()` or
`play()` resolves right away: it reports that the request was accepted, not that
audio is playing, and a later failure when it actually starts on return is not
surfaced — so don't treat that resolution as proof sound is audible.

Timers keep running, so pause polling, animation, and game clocks yourself and
catch up on return:

```jsx
useEffect(() => {
  let timer = null
  const stop = window.mobius.onVisibilityChange((visible) => {
    clearInterval(timer)
    if (!visible) return
    refresh() // catch up at once on return, then resume the cadence
    timer = setInterval(refresh, 5000)
  })
  return () => { clearInterval(timer); stop() }
}, [])
```

`window.mobius.visible` is `true` only while the shell shows this frame and the
tab is visible. `onVisibilityChange(cb)` calls `cb(visible)` immediately and on
every change, and returns an unsubscribe function. A Store app that may run on
an older Möbius checks `window.mobius.runtimeFeatures?.frameVisibility` and
otherwise falls back to `document.hidden` with `visibilitychange`; on those
hosts, pause the app's own sound as well.

Playback the owner starts deliberately and expects to keep hearing (a podcast,
read-aloud, music) keeps playing while the app is hidden if the app opens a
shell media session for it. The drawer then shows a now-playing control:

```js
const send = (message) => window.parent.postMessage(
  { type: 'moebius:media-session', sessionId: 'episode-42', ...message },
  window.location.origin,
)
send({ event: 'open', title: 'Episode 42', playbackState: 'playing' })
send({ event: 'update', playbackState: 'paused' }) // 'loading' | 'playing' | 'paused'
send({ event: 'close' })                            // playback ended
// The drawer's controls arrive as
// { type: 'moebius:media-control', sessionId, action: 'play' | 'pause' | 'stop' }.
```

The page still reads as hidden while such playback continues.

Hidden documents get no animation frames: `requestAnimationFrame` callbacks wait
for the app's return, as they do on a really hidden page. The same hold covers
sound and frame loops from the moment the owner opens the mobile drawer over the
app, so a heavy game cannot starve the drawer and its sound stops before they
pick a destination. The app stays painted beneath the drawer and does not read
as hidden, and closing the drawer picks it back up. Because a covered app gets
no `visibilitychange`, a loop that advances by elapsed time should cap its step,
so the first frame after the drawer closes does not jump the game forward.

A document you nest by setting an iframe's `srcdoc` (through the property or
`setAttribute`) gets all of this with no code. The drawer hold applies to the
shell's main app pane; app views shown elsewhere are held only while hidden.
Nothing else is reached: iframes inserted through `innerHTML`, documents
written with `document.write`, workers, and documents loaded from a URL (such
as a packaged `/app-embeds/` game). Each
child frame of a reached document is still forwarded the verdict as a
`moebius:frame-visibility` message, so a nested document the frame cannot reach
only has to listen:

```js
window.addEventListener('message', (event) => {
  if (event.source !== window.parent) return
  const { type, visible, covered, backgroundPlayback } = event.data || {}
  if (type !== 'moebius:frame-visibility') return
  setGamePaused((!visible || covered) && !backgroundPlayback)
})
```

`<audio>`/`<video>` inside an open shadow root isn't reached either — the
frame's scan doesn't cross shadow boundaries and `play` events don't escape
them — so pause shadow-DOM media yourself from `onVisibilityChange` as well.
Plain (light-DOM) elements and `new Audio()` are handled for you.

---

## Communicating with the shell

```jsx
// Open a new chat with pre-filled text. The owner reviews and sends it.
window.parent.postMessage({ type: 'moebius:new-chat', draft: 'Hello!' }, '*')

// Create an owner-visible chat and submit its first turn reliably.
// Open it only after the runtime confirms that the turn was accepted.
const { chatId } = await window.mobius.chat.start({
  title: 'Prepare projects',
  draft: 'Inspect every ready project and prepare the worthwhile ones.',
})
window.parent.postMessage({ type: 'moebius:open-chat', chatId }, '*')
```

`moebius:new-chat` always opens an editable draft; the owner's own Send is
what approves app-chosen text, so the shell ignores any `autoSend` field.
`window.mobius.chat.start` is the shared first-turn primitive. It creates a
visible app-owned chat, waits for the first message to be accepted, then
returns its id for navigation. Catch errors and preserve the source UI so the
owner can retry without losing work.

Pass `scope: '<one exact job id>'` when a retry, reload, or second pane must
never start the same job twice. Möbius admits at most one first turn per app
and scope while that scope's chat exists: repeating the call after a lost
response returns `{ chatId, outcome: 'reused' }`, even if the owner has since
stopped that turn or removed it from the queue. If the owner deletes the chat,
the scope is released and the next `chat.start` creates a fresh chat. Before
releasing anything the app reserved for an unconfirmed start, call
`await window.mobius.chat.cancelStart({ scope })`. It resolves
`{ outcome: 'cancelled' }` when no turn of that scope will be admitted any
more, or `'started'` with the existing `chatId`. After a cancellation,
`chat.start` for the scope rejects with `error.code` `'scope_cancelled'`;
treat it as final. A new attempt needs a new scope.

To cancel work that already started, `await window.mobius.chat.stop(chatId)`.
Stop ends the running turn. Messages your app queued in that chat go with the
Stop; messages the owner typed stay queued until the owner sends. When Stop
ended the chat's run and settled its queue, the result carries
`stop_receipt: { chat_id, run_id }`: the run Stop ended, or the chat's latest
idle run (`run_id: null` if it never ran). It certifies only that run. Later
work in the chat, such as an owner send, a Wait firing, or a helper result,
runs under a different `run_id`. Bind the cancellation to the receipt's
`run_id`, never to a later `chat.status(chatId)`: a status with another
`run_id`, or with `running: true`, is newer work and is not cancelled. Without
a receipt (`stop_receipt: null`) nothing was certified, even with
`stopped: true`. Keep any reservation and call Stop again later.

`moebius:open-chat` with a `draft` adds that text after the owner's unsent
draft in that chat, keeping their attachments; it never replaces or sends it.
When a message there still awaits resolution, or the draft cannot be saved
there, the draft opens in a new chat instead. It reports nothing back, and what
happens when the chat no longer exists depends on the host. When the app needs
to know the chat exists, or to return the owner to one exact conversation with
no fallback, post
`moebius:open-existing-chat` with a `requestId` of the form
`open-chat:<a>:<b>` and wait for the matching reply. Older hosts ignore this
request, so stop waiting after a few seconds without a reply and keep the
source UI usable:

```jsx
const requestId = `open-chat:${Date.now()}:${Math.random().toString(36).slice(2)}`
window.parent.postMessage({ type: 'moebius:open-existing-chat', requestId, chatId, draft }, '*')
// -> { type: 'moebius:open-chat-result', requestId, ok, result: { outcome } }
// outcome: 'opened' | 'target_missing' (deleted) | 'unavailable' (not reachable
// now, or the chat holds a failed message the owner must resolve first)
```

For a chat the owner usually reads rather than continues, such as an update
resolver your app started, add `preview: true` (without `draft` or
`view`). The shell then shows a read-only preview inside your app's pane,
docked beside the app when it is wide or as a sheet when it is narrow, with
Open chat as the way into the full conversation. Hosts without previews ignore
the option and open the full chat.

The opaque app document cannot name the shell as a target origin, so raw
app-to-shell messages use `'*'`. For reply protocols, require
`event.source === window.parent` plus the exact request/correlation id. These
are routing guards, not authorization; privileged operations still require the
app's server-verified bearer.

### Unread badge on the sidebar row

An app with its own notion of unread items (messages, mentions, tasks waiting
on the owner) can show that number as a pill on its sidebar row. The app owns
the count: report the current total whenever it changes, and `0` to clear it.
The pill replaces the generic new-activity dot while it is shown.

```jsx
const reply = await fetch(`/api/apps/${appId}/badge`, {
  method: 'PUT',
  headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
  body: JSON.stringify({ count: unreadTotal, revision }),
})
// -> { count, revision, kind, applied }: the stored badge and whether this report won
```

**Kind.** A count that is not unread items, such as updates waiting to be
installed, sends `kind: 'updates'` with every report (a report without it is
an unread count). The sidebar then announces it as "3 updates available"
instead of "3 unread" and keeps the new-activity dot beside the pill, since
the count says nothing about other new activity. The default `kind` is
`'unread'`; any other value is refused with 422. A Möbius from before kinds
ignores the field and shows the count as unread, and its answer has no
`kind`, so an app can send `kind` without checking the version. A report's
kind applies with its count: a stale report changes neither.

Tapping an updates count opens the app with the intent `updates`, delivered as
a `moebius:app-intent` message like any other; handle it to show what is
waiting. An app that ignores it just opens, as every app does for an unread
count.

Report from wherever the count actually changes. If items can arrive while the
app is closed, report from the app's service or job (with its `APP_TOKEN`), not
only from the open frame. An app token can only set its own badge.

**Ordering.** When reports can run concurrently, send `revision`: your own
state revision for the data the count comes from, captured together with the
count (for example, read under the same lock that writes it). The platform
ignores a report whose revision is not newer than the stored one and answers
`applied: false`, so a slow, stale report cannot overwrite a fresh one. Do not
use clock time as a revision: clocks have coarse resolution and can move
backwards. Wiping the app's data clears its badge, so revisions may restart
from zero afterwards. If your revisions can otherwise go backwards (you restore
your own data from a backup), recognise it when a report comes back
`applied: false` with a stored `revision` newer than your current one, and send
one report without `revision`: it always applies and resets the ordering.

**Delivery.** Treat the badge as a projection that you reconcile: remember the
last revision the platform acknowledged, and resend until it catches up. A
failed report then repairs itself on a later request instead of leaving a
stale count, and an installation that already has unread items reports them
the first time it runs.

### Refresh the moment something arrives

Polling still leaves a gap after new data lands. When Möbius sees new activity
for the app (an app-attributed notification, or a change to its sidebar unread
badge), the open app hears it at the same instant as the sidebar:

```jsx
useEffect(() => window.mobius.onActivity?.(() => refresh()), [])
```

The nudge carries no content, so treat it as "check now". After a dropped
connection Möbius nudges each open app once. Keep polling as the fallback for
an older Möbius (`window.mobius.runtimeFeatures?.appActivity`) and the
standalone app page.

### Shell shortcuts

Shell shortcuts (Cmd/Ctrl+K search, Cmd/Ctrl+N new chat, Cmd/Ctrl+, back, and
the rest of the shortcut reference) work in your app document by default,
including while a text field has focus. The app frame captures exactly those
chords and nothing else, so every other key reaches the app. Your app document
needs no code for this; documents you nest in an iframe do (below).

An app that needs those chords for its own UI, such as a code editor or a
terminal, turns this off for the whole app in `mobius.json`:

```json
{ "shell_shortcuts": false }
```

Embedded agent chat (`window.mobius.chat(...)`) is covered automatically.
Other documents you nest in an iframe are separate documents, and keys typed
there never reach the app frame. If you author that document (for example an
interactive HTML preview, or a packaged build a wrapper app mounts from
`/app-embeds/by-id/<appId>/…`), add this script to it to give it the same shell
shortcuts. It applies only to a direct child frame of your app document, and the
app frame relays a child's shell action only while that child's iframe has
keyboard focus, so a background embed cannot trigger one:

```html
<script>
(() => {
  const p = window.parent
  let shortcuts = []
  addEventListener('message', (e) => {
    if (e.source === p && e.data?.type === 'moebius:frame-shortcuts') shortcuts = e.data.shortcuts || []
  })
  document.addEventListener('keydown', (e) => {
    if (e.isComposing || e.repeat || e.getModifierState?.('AltGraph')) return
    const hit = shortcuts.find(({ binding: b }) => String(e.key || '').toLowerCase() === b.key.toLowerCase()
      && (e.metaKey || e.ctrlKey) === !!b.mod && e.shiftKey === !!b.shift && e.altKey === !!b.alt)
    if (!hit) return
    e.preventDefault()
    e.stopImmediatePropagation()
    p.postMessage({ type: 'moebius:shell-shortcut', actionId: hit.actionId }, '*')
  }, true)
  p.postMessage({ type: 'moebius:frame-shortcuts-request' }, '*')
})()
</script>
```

---

## Immersive mode — full-screen apps (games)

The shell's top bar takes ~58px a game wants back. An app can ask the shell to hide its chrome and hand over the available viewport. Your background fills that area. Android can paint beneath its punch-hole; the installed Möbius shell on iPhone uses an opaque OS status bar, so an in-shell app cannot paint behind the iPhone notch:

```jsx
useEffect(() => {
  const post = (value) => window.parent.postMessage(
    { type: 'moebius:immersive', value, appId }, '*')
  post(true)
  return () => post(false)
}, [appId])
```

- `value: true` hides the top bar while your app is the active canvas; `value: false` (your effect cleanup) restores it. The shell also restores chrome on app switch or unmount on its own, so you can't strand the user — but post the cleanup anyway for the in-place case.
- **Keep controls clear of cutouts and gesture areas** wherever the host allows edge-to-edge painting: pad HUD / score / buttons with the canonical `--mobius-safe-top/right/bottom/left` CSS variables on `:root`. The top-level host resolves `env(safe-area-inset-*)` and forwards concrete values into the opaque app frame, where direct `env()` values may be zero. The host **zeroes them while your app is windowed**, so `padding-top: max(12px, var(--mobius-safe-top))` stays compact when not immersive. It re-forwards on rotation, VisualViewport changes, and Home Screen resume.
- The shell renders its own floating exit button at the top-left (safe-area inset) while immersive. Don't draw a competing exit control, and keep critical tap targets out of that corner. If the user taps it, the shell stays in normal chrome until your app remounts and posts again — respect that choice; don't re-post on a timer.
- Standalone opens (`/apps/<slug>/`) use the same AppCanvas host without the
  workspace chrome. The host still receives this message and tracks immersive
  state; covering the OS status bar is separate (see below).
  The forwarded `--mobius-safe-*` variables remain portable across workspace
  and installed entry points.

### Requesting the most immersive OS presentation

`viewport-fit=cover` allows edge-to-edge painting where the OS permits it, while the safe variables above keep controls clear. Every installed iPhone app at `/apps/<slug>/` reuses the shell’s opaque status-bar policy (`default` style, tinted to the active theme’s background), including `display: fullscreen` games: the app cannot paint under that OS-owned strip. Hiding the Möbius toolbar is separate from asking the browser or OS to remove its own status bar:

- **Installed standalone PWA** — declare `"display": "fullscreen"` in your `mobius.json` to request the browser's most immersive supported launch. Supported Chromium installs can remove the OS status bar. iOS accepts the display mode but can retain its OS status bar, so safe-area padding remains mandatory. Valid values: `standalone` (default), `fullscreen`, `minimal-ui`, `browser`.
- **In-shell (inside Möbius)** — Möbius itself is one `display: standalone` PWA. On supported browsers, dropping the OS status bar at runtime requires the Fullscreen API, granted **only on a user gesture**. Request it on the player's first tap (re-requesting after a system-gesture exit); the shell calls `exitFullscreen()` for you when the game is left:

  ```js
  // in the game's own entry document — where the tap actually lands
  window.addEventListener('pointerdown', () => {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen?.().catch(() => {})
    }
  }, { passive: true })
  ```

  Element fullscreen remains unavailable for this path on iOS. In a launch where `matchMedia('(display-mode: fullscreen)').matches`, skip the redundant request — but do not infer that iOS removed its own status bar.

### Mouse-look, controllers, and motion sensors

App frames, including the shell, standalone, and public-link hosts, grant pointer
lock, the Gamepad API, and the device motion sensors directly, so an app uses the
ordinary browser APIs:

- **Pointer lock:** call `canvas.requestPointerLock()` from a click, then read
  `movementX`/`movementY`. Esc always releases it; show a "click to play"
  overlay on `pointerlockchange` when it is released. Phones have no pointer
  lock, so keep touch controls as the mobile path.
- **Gamepad:** poll `navigator.getGamepads()` each frame after a
  `gamepadconnected` event. Controllers only report once the page has focus
  and a button is pressed.
- **Motion and tilt:** listen for `devicemotion` (acceleration, rotation rate)
  and `deviceorientation` (alpha/beta/gamma angles). Where
  `DeviceMotionEvent.requestPermission` exists (iOS), call it from a tap
  before listening and handle `'denied'`; elsewhere events simply arrive.
  These fire only while the app is visible, and a desktop browser usually
  reports no motion at all, so keep a non-motion fallback. Background or
  long-running motion recording is not available to apps this way.

### Splash / status-bar color

Set `"theme_color"` and `"background_color"` (`#rrggbb`) in `mobius.json` to pin the OS splash + status-bar color to your app's own background. Omit them and Möbius defaults the status bar to the owner's current **theme** color (not a color sampled from your icon), so an undeclared app still blends with the platform.

---

## Token scoping

Mini-apps receive a scoped token (not the owner's full JWT). It CAN access: storage, proxy, app-attributed chats, notifications, push, uploads, app endpoints, and the read-only model list (`GET /api/models`). It CANNOT access: auth, settings, or owner-only chat endpoints.

---

## Back-gesture support (on-demand — skip unless your app has internal navigation)

Most mini-apps don't need any of this. **Skip unless your app has drill-downs, modals, or nested views.**

For simple internal navigation, use the runtime helper. It asks the shell to
install a real top-level back target and keeps that entry reversible, so Back
closes the nested view and browser Forward reconstructs the same view:

```jsx
const navRef = useRef(null)

async function openDetail(item) {
  navRef.current?.close()
  let handle = null
  handle = window.mobius.nav.open('app-detail', {
    onBack: () => {
      navRef.current = null
      setSelected(null)
    },
    onForward: () => {
      navRef.current = handle
      setSelected(item)
    },
  })
  navRef.current = handle
  const { status } = await handle.outcome
  if (navRef.current !== handle) {
    handle.close()
    return
  }
  if (status !== 'owned') {
    navRef.current = null
    return
  }
  setSelected(item)
}

function closeDetail() {
  navRef.current?.close()
  navRef.current = null
  setSelected(null)
}
```

`outcome.status` tells the app what happened to the requested **host back
target**:

- `owned` — the current AppCanvas host installed it; render the nested view.
- `rejected` — the shell refused the request, so no back target exists; stay on
  the current view. With navigation-ready hosts, a hidden cached frame waits
  until visible before sending; being hidden alone does not reject the request.
- `timeout` — shell ownership is unknown after a sent request times out (the
  visibility wait has no timeout). Stay on the current view; the helper
  keeps the request correlation briefly and removes a late-installed target.
- `error` — the request could not be sent, so no back target exists; stay on the
  current view.
- `cancelled` — your code called `close()` before the shell answered; do not
  render the abandoned view.
- `unavailable` — the runtime was invoked outside AppCanvas; do not render the
  nested view. This is a degraded or unsupported mount, not a second host mode.

Unknown future statuses should be treated like failure. `handle.ready` remains
as a compatibility promise (`true` only for `owned`), but its historical
`false` folded all other outcomes together. New code should use `outcome`.

The runtime can also give every owned `nav.open` level an edge swipe, but
Möbius turns it on for no device yet, so keep a visible Back for nested views.
Where a host turns it on, a swipe right from the app's left edge does exactly
what system Back does for the newest level, so it runs that level's `onBack`.
It stays off while a modal dialog is open (`<dialog open>`, or `role="dialog"`
with `aria-modal="true"`) and beside a pane divider, and a nested iframe inside
the app never receives it. Do not build your own edge-swipe Back: where the
system already has one, one swipe would go back twice.

### Android back-preview — host-mediated back protocol

The swipe-back gesture renders a preview of the previous screen from a top-level history snapshot. Iframe `history.pushState` is invisible to that mechanism, so iframe-history-only apps get a blank preview. `window.mobius.nav.open(...)` wraps the AppCanvas-mediated protocol below, including timeout handling; use the raw postMessage form only for legacy apps or custom choreography.

```jsx
function navPushAndAwaitAck(label) {
  const requestId = `np-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
  return new Promise((resolve, reject) => {
    function onMsg(e) {
      if (e.source !== window.parent) return
      if (e.data?.requestId !== requestId) return
      if (e.data.type === 'moebius:nav-push-ack') {
        window.removeEventListener('message', onMsg); resolve()
      } else if (e.data.type === 'moebius:nav-push-rejected') {
        window.removeEventListener('message', onMsg); reject(new Error('nav-push rejected by shell'))
      }
    }
    window.addEventListener('message', onMsg)
    window.parent.postMessage({ type: 'moebius:nav-push', label, requestId }, '*')
  })
}

async function openArticle(article) {
  try { await navPushAndAwaitAck('article-detail') } catch { return }  // shell rejected; stay on the list
  setSelectedArticle(article)  // safe to render the nested view now
}

// On the app's own in-app back tap (X button, swipe handler):
window.parent.postMessage({ type: 'moebius:nav-pop' }, '*')

// Listen for the shell to tell you the user back-gestured:
useEffect(() => {
  function onMessage(e) {
    if (e.source !== window.parent) return
    if (e.data?.type !== 'moebius:nav-back') return
    closeNestedView()  // your app's own state mutation
  }
  window.addEventListener('message', onMessage)
  return () => window.removeEventListener('message', onMessage)
}, [])
```

(Vanilla-JS variant: same messages and exact source/correlation checks, just
`await new Promise(...)` and plain functions instead of React hooks. An opaque
frame's `window.location.origin` is `"null"`; never use it as `targetOrigin` or
as an authorization signal.)

The shell installs a back-sentinel in its own history on `nav-push`, so the OS snapshots the list page underneath for the preview; on back-gesture the shell consumes the sentinel and forwards `moebius:nav-back` to you instead of changing its own view. Single back-press, real preview.

**Rules of the protocol:**

- Pick ONE model per nested-view level — combining `iframe.history.pushState` with this protocol scrambles the back stack.
- Prefer the reversible object form
  `nav.open(label, { onBack, onForward })`. The legacy
  `nav.open(label, onBack)` form remains valid, but its nested view is
  intentionally destructive: browser Forward can return to the app's base
  route only, not reconstruct that view. That fallback is still a normal shell
  step—the next Back leaves the base route once; it is never a ghost sentinel.
- A nested iframe participates in Chromium's *joint session history*. Mount it
  once with its final `srcDoc`/URL. Changing `srcDoc`, `src`, or calling its
  own `history.pushState` after the app sentinel is installed can create an
  invisible extra Back step (the apparent “takes two Back gestures” bug).
  Prepare remote images/content before mounting, or update an already-mounted
  document through `postMessage` without navigating it.
- With the runtime helper, every code path that exits a nested view (including
  the in-app X button) MUST call its own `handle.close()`. The helper sends the
  matching `nav-pop` only when it actually owns a shell entry. Raw-protocol
  callers must pair `nav-push` and `nav-pop` themselves; skip the pop and the
  next back gesture is silently consumed by the host.
- The host caps pending sentinels at 20 per app. On overflow it responds `{type:'moebius:nav-push-rejected', requestId}` — the helper above rejects its promise, so you simply don't render the nested view. If you bypass the helper, treat a rejection as a hard "stay where you are" and do NOT increment your local counter, or your count drifts above the host's permanently and the next `nav-pop` consumes the wrong sentinel.
- The `requestId` is optional on the wire (the shell echoes whatever you send), but use a fresh id per push when multiple can be in flight — a stale ack can otherwise resolve a later promise.

**Across app switches:** app-sentinels are preserved across drawer-driven app switches. Nest 2 levels in app A, drawer-tap to app B, and the user gets browser-style back (first back returns to app A showing its nested view, then unwinds app A, last back exits). Your iframe stays mounted in the LRU cache while invisible, so its state is preserved until the frame is recreated (see *Keep your place across reloads*) — just respond to `moebius:nav-back` correctly even when currently invisible (by the time it arrives, your iframe is visible again).

**Forward restoration:** the runtime retains each reversible entry's handlers.
After Back it keeps the entry dormant; when browser Forward revisits the same
shell slot it calls that entry's `onForward`, then acknowledges successful
restoration to the shell. If the iframe was evicted/reloaded and the closure no
longer exists, the fresh runtime explicitly rejects restoration and the shell
retires that ghost slot instead of swallowing the next Back. The
`reversible`, `moebius:nav-forward`, and forward-result messages are runtime
internals: raw-protocol callers remain one-way and must not set `reversible`
themselves. For multi-level navigation, each level needs its own reversible
helper closure; labels are diagnostic, not a serialized navigation tree.

### Keep your place across reloads

The shell recreates an app's frame when its code changes (an agent apply or a
Store update), when the bounded frame cache evicts it, after a crash, and when
the shell itself reloads. In-memory state, including `nav.open` handlers, is
gone then. Settings writes (pin, rename, permissions, icon) do not reload it.

An app with nested views reads `window.mobius.nav.location` on start and reports
its current place with `nav.setLocation(value)`.

- The location is a small JSON value: at most 4 KiB as UTF-8 JSON
  (`RangeError` above that, `TypeError` for non-JSON). Keep ids and view names
  in it, and drafts or larger state in `window.mobius.storage`.
  `setLocation(null)` clears it.
- Finish asynchronous restoration before reporting: the first report replaces
  the saved place. Restore outer views before inner views, and cancel a pending
  restoration if a newer destination arrives or the component unmounts.
- Restore through the same path as a user action, so a restored nested view
  calls `nav.open(...)` and Back still works. Treat the saved value as untrusted
  input: check its ids against loaded data and fall back to the start view.
  `nav.open` waits for promotion and visibility. Restoration never moves pane
  focus: reusing the current retired history slot proceeds even in a background
  pane; adding a history entry waits for pane focus. `ready` and `outcome` can
  stay pending until that focus arrives, without an ownership timeout running.
  The timeout runs only while a sent request awaits an ownership reply. Closing
  an unsent handle cancels it. Mount the app before awaiting restoration; do not
  add timers to retry it.
  Restoring several nested levels in the shell can leave inactive browser
  history slots, requiring extra Back presses after the restored views close.
- The shell keeps one location per app installation for the current browser
  tab. It survives a shell reload, not closing the tab, and is cleared on sign
  out, or when this shell wipes app data or uninstalls the app. Other apps never
  receive it.
- Feature-detect with `typeof window.mobius?.nav?.setLocation === 'function'`
  (or `window.mobius.runtimeFeatures.navLocation`); without it the app starts at
  its home view as before.
