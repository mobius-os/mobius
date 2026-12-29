# Mini-app quickstart — ordinary local apps

Base workflow for every local Möbius mini-app create or update. Read it with
`visual-testing.md` and `notifications.md` in the same initial call. Add
`building-apps.md` for advanced runtime needs, `cron.md` for schedules, and
`app-component-shapes.md` only for shapes the UI kit lacks, such as chat.

This is the complete workflow for a focused app with ordinary JSX,
app-scoped storage, and no unusual host integration. Add `building-apps.md` to
the initial read only when the request already needs one of its advanced paths:

- wrapping or packaging an existing site/game;
- an installable or upstream-tracked app;
- external fetching/proxying or a separate service;
- secrets, cross-app access, concurrent writers, raw file storage, or
  product-level offline support;
- microphone/device capabilities;
- an embedded agent, immersive mode, or internal navigation/back handling.

Add `cron.md` instead for a scheduled/background job. Add the component catalog
only when its summary names a structure the brief actually needs.

For an ordinary one-screen or small multi-card app, do not load another build
skill later in the turn unless a newly discovered requirement crosses one of
those boundaries.

## Product target: fast, useful, and delightful

Speed to the first usable preview is part of the product. Build one coherent,
visually intentional primary interaction and apply it as soon as it works.
Then refine it while the partner can see and try the live app.

The first slice is not a blank shell or wireframe. It should already have:

- one real working interaction;
- deliberate hierarchy, spacing, typography, and colour;
- responsive layout and 44px touch targets;
- visible focus states and reduced-motion handling;
- a meaningful empty/default state;
- a small, focused feature set.

Polish the core interaction; do not delay the preview for secondary features,
packaging research, speculative screens, or exhaustive checks.

For a one-screen app, keep the first applied revision compact. If it is growing
toward roughly 500 lines before the partner can see it, cut secondary controls,
extra presets, elaborate completion effects, and nonessential saved settings.
One beautiful working interaction visible sooner is better than a complete
product hidden for another minute. Add only the refinements that materially
improve the requested experience after the first apply.

## The common sequence

### 1. Check only what can change the decision

Read the compact live app list once and update an existing app with the same
purpose instead of duplicating it:

Call the `list_apps` tool. It returns compact identities; do not rebuild a
`curl | python` pipeline or print the full capability payload.

When the request is for something others would want too (a habit tracker, a
shared board), call it again with `official: true`. If an official app covers
it, don't build a copy: link its `store_page` and record one `owner_input`
question, with that app as the recommended choice and building their own as the
other. Suggest only official apps; partners find community apps in the App Store
themselves.

Do not search GitHub or the App Store for a uniquely named personal app.
Search the wider ecosystem only when the partner asked for something
installable/shareable, named an existing product, or the request is likely to
match a shipped app exactly.

### 2. Create the first usable slice

Create `/data/apps/<slug>/` with:

```text
index.jsx
mobius.json
README.md
icon.png
.gitignore
```

Do not initialize, stage, or commit the app repository by hand. The explicit
apply operation creates the per-app repository and records each accepted
source revision.

The entry shape is:

```jsx
export default function App({ appId, token }) {
  return <div>{/* app */}</div>
}
```

Build the interface from the Möbius UI Kit. `@mobius/ui` is part of the
platform, like `react`: the compiler bundles it into the app, so it works
offline and needs no install. Its parts already follow the Möbius look (the
live theme's colours, the shared corners, spacing, type, 44px targets, focus
rings, reduced motion, keyboard and screen-reader behaviour). A theme change
reaches every app at once; a kit fix reaches an app at its next apply.

This is for new apps and new screens. Leave the look of an existing app alone
unless its owner asked for a redesign: a small fix does not move it to the kit,
even when `validate-app.py` says the app does not use it.

```jsx
import { useState } from 'react'
import { Plus } from '@openai/apps-sdk-ui/components/Icon'
import {
  AppShell, AppHeader, ContentContainer, Section, Button, IconButton,
  SearchField, List, ListRow, EmptyState,
} from '@mobius/ui'

export default function App() {
  const [query, setQuery] = useState('')
  const items = []
  return (
    <AppShell header={<AppHeader title="Reading list" subtitle="12 saved"
      actions={<IconButton label="Add" icon={<Plus />} />} />}>
      <ContentContainer>
        <SearchField value={query} onChange={setQuery} placeholder="Search" />
        <Section title="Saved">
          {items.length
            ? <List inset>{items.map(i => <ListRow key={i.id} title={i.title} chevron onClick={() => {}} />)}</List>
            : <EmptyState title="Nothing saved yet" actions={<Button>Add a link</Button>}>Saved links show up here.</EmptyState>}
        </Section>
      </ContentContainer>
    </AppShell>
  )
}
```

What the kit has (props are in `/data/platform/frontend/src/appkit/README.md`):

- layout: `AppShell`, `AppHeader`, `PageHeader`, `ContentContainer`,
  `Section`, `Stack`, `Grid`, `SplitPane`, `Toolbar`, `BottomNavigation`.
  A screen opened from another one gives `AppHeader` a
  `back={{ label: 'Lists', onClick }}` instead of a title and starts its
  content with `<PageHeader large title=… />`. The button is all the kit
  gives it: for the phone's Back, follow "Back-gesture support" in
  `building-apps.md`;
- controls: `Button`, `IconButton`, `Field`, `Input`, `Textarea`, `Select`,
  `SearchField`, `Checkbox`, `RadioGroup`/`Radio`, `Switch`, `Slider`,
  `SegmentedControl`, `Tabs`/`Tab`/`TabPanel`;
- content: `Card`, `List`, `ListRow`, `Avatar`, `AppIcon`, `Badge`,
  `StatusIndicator`, `Divider`, `Table`, `CodeBlock`, `FilePreview`;
- overlays: `Modal`, `BottomSheet`, `ConfirmDialog`, `Popover`,
  `DropdownMenu`, `ContextMenu`, `Tooltip`;
- feedback: `useToast` (call it in a component inside `AppShell`, not in the
  one that renders it), `Banner`, `Alert`, `Spinner`,
  `Skeleton`, `ProgressBar`, `EmptyState`, `ErrorState`, `LoadingState`.

What a tap does decides which control it is:

- it changes which items the list right below shows, or their order: a filter
  bubble (`app-component-shapes.md` §8a; the kit has no part for it);
- it opens another page or view of the app: a text tab (`Tabs`);
- it does something: a compact button as wide as its label (`Button`);
- it changes a setting: a `Switch` for on or off, a `SegmentedControl` for two
  values, a `Select` for three or more. The kit's `Select` draws its own arrow; a
  plain `<select>` shows the browser's against the right edge.

Use a kit part wherever one fits; do not rebuild a header, button, search
field, list row, tab bar, sheet or toast by hand. Write your own markup and
CSS only for what makes the app itself: the board, the chart, the game, the
player. To adjust a kit part, add your own class next to its `m-` class
(your rule comes later in the page and wins at the same weight) rather than
copying it. `validate-app.py` warns when an app redraws a kit part by hand or
types raw colours and sizes.

For the app's own parts, keep a single module-level stylesheet and render it
once:

```jsx
const CSS = `
  * { box-sizing: border-box; }
  .my-root {
    min-height: 100%;
    color: var(--text);
    background: var(--bg);
    font-family: var(--font);
  }
`
```

Use Möbius theme variables (`--bg`, `--surface`, `--surface-2`, `--text`,
`--muted`, `--border`, `--accent`, `--font`). Colour roles keep text and
labels readable in both modes:

- Text is never accent-coloured. Body text, labels, ghost-button labels and
  links use `--text` (secondary text `--muted`); a link is marked by an
  underline (`color: inherit; text-decoration: underline;
  text-underline-offset: 2px`), not by colour. Do not use `--accent` or
  `--accent-text` as a text colour.
- Status text may use `--danger-text`, `--green-text` or `--warning-text`;
  each reads on `--bg`, `--surface` and `--surface-2`.
- Purple marks a detail, never an area. A primary button uses `--btn-fill`
  (hover `--btn-fill-hover`, edge `--btn-edge`) with a semibold `--text` label; a
  selected row or tab uses `--sel-fill` plus weight or a check, a selected
  filter bubble is inverted (`app-component-shapes.md` §8a); a focused field
  `--focus-edge`; a screen's one main action may be the inverted
  `--strong-fill`/`--strong-fg`. Give each a base fallback, such as
  `var(--btn-fill, var(--surface-2))` or `var(--strong-fill, var(--text))`.
- A count badge uses `--accent-fill`; danger and success fills use
  `--danger-fill` / `--green-fill`; each is labelled with `--accent-fg`.
- `--accent`, `--danger`, `--green` and `--warning` stay for dots, borders,
  focus rings, progress, spinners and status icons, not text, buttons or
  selection.

Add a short app-specific prefix to classes. Prefer CSS classes over inline
style objects except for truly computed values. Use generic interface icons
from the OpenAI Apps SDK UI rather than Lucide, hand-drawn SVG, emoji, or text
characters:

```jsx
import { Plus, Search, Trash } from '@openai/apps-sdk-ui/components/Icon'
```

Keep custom imagery only when it carries real domain identity, such as a flag,
provider logo, chart, sport, instrument, or game object. App-brand artwork is
also separate from interface chrome and remains the app's own asset.

For an ordinary app, make one strong visual decision—a calm breathing orb, a
bright decision wheel, a tactile stack of cards—then support it with restrained
chrome. Visual richness should come from hierarchy, composition, motion, and
state feedback, not extra screens.

A few defaults keep every app readable and operable:

- **Type floor:** meaning-bearing text (labels, status, metadata, controls) is
  at least 12px. Dense domain UI such as instrument scales, map labels or
  chart ticks may go smaller; mark that line `mobius-ui: allow` with the reason
  and check it at rendered size.
- **Input semantics:** give each field the `type`, `inputMode`,
  `enterKeyHint` and `autoComplete` its meaning implies (for example
  `inputMode="decimal"` for an amount, `autoComplete="off"` for a search box),
  and keep focusable fields at 16px.
- **Reduced motion:** under `prefers-reduced-motion: reduce`, replace movement
  with an instant or opacity change, including JS-driven animation.
- **Modals:** focus moves in and stays, Escape and Back close, and focus
  returns to the opener. The kit's `Modal`, `BottomSheet` and `ConfirmDialog` do
  all of it, Back included; a dialog of your own registers Back itself (catalog
  Sheet).
- **Dates and times:** format with `Intl` in the viewer's locale and time zone
  rather than a hardcoded locale.

The manifest should truthfully describe the local app. A typical private app
uses:

```json
{
  "id": "my-app",
  "name": "My App",
  "version": "0.1.0",
  "description": "One useful sentence.",
  "entry": "index.jsx",
  "icon": "icon.png",
  "offline_capable": false,
  "permissions": {},
  "source_files": []
}
```

List every imported sibling source file in `source_files`. Keep
`offline_capable` false for a new app and preserve an existing app's value on
update; see `building-apps.md` if offline use is a real product promise.

If the app needs a Debian package, a Python package or a global npm tool in the
container, declare it in the manifest too, or it is lost on the next container
image; see "Dependencies" in `platform-maintenance.md`. This adds no libraries
to the app's page code, which imports only the supported list
(`building-apps.md`, "Libraries").

Privileged grants (`manage_apps`, `manage_skills`, `github_access`,
`github_connect`, `filesystem_access`, `connections_manage`, `connect_manage`)
come only from a reviewed Store install. A local app's manifest value for them
is ignored and the owner has no route to grant them, so do not plan a local
feature on them.

The manifest's `icon` is the package-artwork source of truth: apply validates
and materializes that exact accepted file, so do not upload a second copy after
applying. The apply helper also applies the offline flag and versioned
`capabilities` object; do not patch the app row separately.

Edit `mobius.json` surgically: change only the span you mean to change. Do not
round-trip it through a full `json.dumps(...)` rewrite — Python's default
`ensure_ascii=True` turns every non-ASCII character into `\uXXXX` and can
reorder keys or reflow whitespace. The meaning is unchanged, but the bytes
differ, and a later Store update then has to reconcile manufactured drift
against the reviewed upstream. The same applies to any tracked JSON.

### 3. Apply once early, then after each coherent revision

As soon as the first slice compiles and contains one real feature, call the
`apply_app` tool with `source_dir: /data/apps/<slug>`.

For a Store-installed app, ordinary apply deliberately accepts local UI source
while preserving the Store-reviewed manifest, skills, permissions, schedules,
and project templates. If—and only if—the partner explicitly chose to make the
local package manifest authoritative for this revision, pass
`accept_local_package: true`.

This keeps the app's Store provenance while accepting the validated local
runtime declarations, permissions, project templates, skills and schedules,
icon, and static assets. It does not import installer-owned storage seeds. A
later Store update then merges its manifest changes into the accepted manifest
the same way it merges source, and only access the partner has not accepted
asks again. If `mobius.json` changed again after acceptance, the update uses
the reviewed upstream manifest until that change is accepted too. Never use it
merely to make an ordinary source edit take effect or to work around a
manifest/permission guard.

It validates the manifest and complete source tree, compiles and commits that
exact revision, returns a compact receipt with `app_id` and `open_path`, and
emits one live-preview action tied to this
building chat. That action keeps the partner's focused pane untouched. On a
phone it leaves Standard/Builder mode and the visible screen unchanged, parking
the app until the partner taps the preview CTA. On a larger screen it opens the
app in a companion pane when possible, or switches the app inside an existing
unfocused companion pane. If neither is safe, it parks as an inactive tab.
Reuse that numeric ID for preview, storage, notifications, and later actions;
do not list apps again after a successful apply. Do not send a separate
`open_item`.

Afterward, edit source files normally and apply again once the change
is coherent enough to preview. Each successful apply live-swaps the already
open app, so the partner can watch and try the build as it gains layers. For a
material build, the first apply is a beginning rather than the closeout: keep
refining in coherent visible passes instead of holding every feature until one
final reveal. A trivial fix may still be one pass. A failed apply keeps the
prior version live and returns the compiler or validation error directly.
Saving alone deliberately does not publish a half-written draft.

The app surface is the primary progress view; the visible intent sentence at
the start of the turn is its first cue. Use `build_phase.py` only when the
partner benefits from a real milestone:

- the first preview is available;
- verification/refinement has begun and substantial work remains;
- the build is complete.

Combine a phase signal with a tool call doing real work. Do not add a separate
tool call merely to announce an internal step.

### 4. Use app-scoped storage only when the feature needs it

For ordinary private records:

```js
const store = window.mobius?.storage
const value = await store.get('state.json')       // parsed JSON or null
await store.set('state.json', nextValue)          // value itself; no envelope
```

**JSON documents go to keys ending `.json`** — the body IS the document, no
envelope. Writing a JSON object to any other extension is rejected with a 400
(text files take a raw `text/*` body or the `{"content": "..."}` envelope), so
a wrong extension silently loses nothing only because the server refuses it:
name the key `.json` from the start.

Handle storage failure visibly and keep a usable in-memory fallback. A `set`
or `remove` the server refuses rejects (`code: 'dead_letter'`); only `{
synced: true }` means the server has it. Subscribe
so the open app repaints after its own writes from other views:

```js
const unsubscribe = store.subscribe('state.json', setValue)
```

A subscription fires for this app's own `set`/`remove` and when its own queued
writes sync — **not** for a write made outside the running app (an agent chat
turn, a cron job). A view showing externally-written data must re-read with
`get()` when it becomes visible, plus a modest interval while visible; the
re-read also notifies subscribers when the server value changed (see
`building-apps.md`).

Do not probe guessed keys. If records are split across keys, keep an explicit
index or use `store.list()` for best-known display. If behavior depends on
complete membership—such as deciding that a collection is empty, seeding
defaults, or deleting records—switch to `building-apps.md` and use
`store.listWithStatus()`; `complete: false` means unavailable or partial, not
empty. Do not use `localStorage`, IndexedDB, native `alert`/`confirm`/`prompt`,
or owner credentials.

Hidden apps stay loaded. Möbius pauses their sound and reports the page as
hidden, but timers keep running: pause polling, animation, and game clocks
while `window.mobius.visible` is false and resume them from
`window.mobius.onVisibilityChange(cb)` (see `building-apps.md`).

### 5. Verify the rendered app without exploring the whole shell

Use the already-loaded `visual-testing.md` workflow. Start with the
readiness-gated, overlay-free app helper:

```bash
bash "$SCRIPTS_DIR/preview_app.sh" <app-id>
```

It waits for the app frame to mount, captures into the chat media directory,
and prints the embed line. View that PNG before describing it.

For interaction testing, switch the browser driver into the app frame, then
snapshot there so the shell and drawer do not consume the context:

```bash
agent-browser snapshot -i -d 2
# Find: Iframe "<app name>" [ref=eN]
agent-browser frame @eN
agent-browser snapshot -i
# interact and re-snapshot inside the frame
agent-browser frame main
```

The shallow parent snapshot creates the documented iframe ref without dumping
the full shell. Use that ref rather than a CSS frame selector: response-sandboxed
opaque frames can be absent from the selector resolver even though their browser
frame and accessibility subtree are healthy. Use returned refs, re-snapshot
after any DOM change, and verify one complete primary flow plus persistence when
the app saves data. Do not use
`wait --text` for iframe content; it observes the top-level document. The
preview helper already gates the initial frame readiness and prevents
product-owned top-document walkthrough/install overlays from mounting in this
isolated browser session; it does not mark onboarding complete.

Check the partner's actual viewport first. Add one phone-sized check only when
the supplied viewport is not already phone-sized or the layout materially
changes on small screens. For a height-sensitive app (an instrument, game,
canvas or fixed-height workspace), also check a short landscape viewport such
as 844×390 and confirm the core controls stay reachable. Make sure the app
reads in both light and dark themes; `visual-testing.md` says how to check the
other theme without changing the owner's. Keep only screenshots that show a
useful distinct state—never a loader, drawer transition, or redundant
verification frame.

The default visual-test budget for an ordinary one-screen app is:

1. one readiness-gated preview that you view;
2. one batched primary-flow interaction, followed by a scoped snapshot and
   console/error check;
3. one responsive check when needed.

Do not call browser `--help` during this path; the commands above and
`visual-testing.md` are the contract. Do not test every secondary control or
capture the same state twice. If a check exposes a real defect, fix it and
repeat only the affected check.

### 6. Close in one pass

Run validation once:

```bash
python "$SCRIPTS_DIR/validate-app.py" /data/apps/<slug>
```

`INCONCLUSIVE` (exit 3) or an apply `build_stalled` means the machine was too
busy to finish the build, not a source error: retry later instead of editing.

Do not run `git add` or `git commit`. `apply_app` owns every accepted source
commit and leaves later edits as an unpublished draft until the next apply.
Repository status is diagnostic: a clean tree confirms the applied revision,
while a dirty tree means an edit still awaits apply.

Send the app-complete notification using the already-loaded `notifications.md`,
embed the useful render before describing it, state what the app does, and
invite optional adjustments without blocking the completed turn.

Only when `contributing.md` appears in the session's **Installed app skills**
and the work is plausibly reusable by other Möbius users, offer to prepare it
in Contribute. Do not read the full contribution skill or search upstream
merely to make that offer; read it only if the partner asks to proceed.

## Stop and load the advanced skill when needed

Switch to `building-apps.md` if the common path stops being truthful—for
example, the app needs a proxy, a service, cross-app permissions, secrets,
concurrent writes, packaged assets, an embedded agent, device capabilities,
immersive mode, or a shell-mediated back stack. Name the new requirement before
loading the advanced procedure; do not silently improvise a parallel mechanism.
