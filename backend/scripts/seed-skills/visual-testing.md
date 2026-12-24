# Visual testing and screenshots

Visual-testing extension for Möbius shell and app work. Read it alongside
`building-apps-quickstart.md` for every mini-app build/update, or alongside
`theming.md` for shell UI changes; it owns browser interaction, screenshots,
and visible evidence.

Read `visual-testing-advanced.md` too, in full, before any of these:

- pointer input inside a mini-app frame (raw `mouse`, `hover`, `get box`,
  press-and-hold, drag, a canvas point) or scrolling with `mouse wheel` or an
  inner scroller;
- loading older messages of a long chat, or any `agent-browser network`
  command or HAR (its output contains credentials);
- a capture that stops on a hidden page, checking typography or fonts, or full
  Chrome (extensions, its built-in PDF viewer).

## Drive the rendered page with agent-browser

`agent-browser` is a CLI wrapping a headless Chromium with a persistent session — your visual testing tool. Seeing the app as it renders beats trusting the code for anything visual.

**To screenshot any Möbius page, call the `screenshot` tool — never `agent-browser open` it directly.** Your browser starts with an empty `localStorage`, so opening a Möbius URL lands on the login wall and every screenshot is the password form. The tool runs the authenticated helper at the owner's viewport, saves the image in this chat's served media, and returns the image to you plus the exact embed line for the owner. Routes: `/` the shell, `/shell/?chat=<id>`, `/shell/?app=<id>` (a mini-app in the shell, numeric id), `/apps/<slug>/` (its standalone page); `content_only: true` hides product overlays. It needs write access.

For an already-open page (`--current-page`) or a specific output path, use the
helper itself: `bash "$SCRIPTS_DIR/agent-screenshot.sh" [--current-page] <route> <out.png>`.

This chat's own `agent-browser` commands and these captures share one browser
session. The platform launches the turn's browser with the same settings the
helper uses at the owner's viewport, so you can open a page, interact with it,
and then capture it with `--current-page`. Do not change `AGENT_BROWSER_*`
variables or `MOBIUS_SCREENSHOT_REAL_BROWSER` on commands for this chat's
session: a command with different launch settings restarts that browser on a
blank page, and the prepared state is lost. A separate named session, like the
full-Chrome recipe below, is unaffected. A `--current-page` capture of a blank page fails
immediately with that message. The browser also closes itself after about three
minutes without a command to free the server's memory, so after a longer pause
open the page again before a `--current-page` capture.

`preview_app.sh <id>` and `preview_shell.sh [chat_id]` are thin wrappers over it
for those two common cases. `preview_app.sh` is readiness-gated and uses
ephemeral content-only mode: it waits for the real post-render frame-mounted
state and prevents product-owned walkthrough/install overlays from mounting in
that isolated browser session without writing onboarding or dismissal state.

Raw `agent-browser open <url>` is for **non-Möbius pages only** (an external site you're scraping or sanity-checking) — it has no auth dance, so it shows the login wall for any Möbius route.

After changing state or temporarily injecting CSS into an already-open Möbius
page, capture the result through the same verified boundary without navigating:

```bash
bash "$SCRIPTS_DIR/agent-screenshot.sh" --current-page <route> <out.png>
```

Do **not** fall back to raw `agent-browser screenshot` for a Möbius comparison;
that bypasses the real display density, exact-font readiness, freshness, and
atomic-output checks. Raw capture remains appropriate for non-Möbius pages.

**Capture the "before" first.** Before you edit anything people can see,
capture the state you are about to change, at the owner's viewport and then,
last, at 390 px wide (see the width override below), straight into this chat's
media folder. A pull request for a visible change needs that before/after
pair, and once the edit is live there is no cheap way back: the helper captures
only the build being served. If the edit already landed without a before shot,
do not rebuild an older tree, stand up a proxy, or upload images yourself. Say in the pull request body that the before
screenshot is missing, and describe the earlier state in words.

The helper always applies `$VIEWPORT_WIDTH`/`$VIEWPORT_HEIGHT`, including on
`--current-page`, so a manual `agent-browser set viewport` is overwritten. To
capture a different width, override the environment variables for that one
invocation (`VIEWPORT_WIDTH=390 VIEWPORT_HEIGHT=844 bash
"$SCRIPTS_DIR/agent-screenshot.sh" …`). The helper's auth probe requires the
server to be reachable: it cannot capture while the backend is down, by design.
Desktop pointer settings apply from 1024 px wide. An override that crosses
1024 px from the owner's width, in either direction, relaunches the shared
browser with the other launch settings, and only the helper's own process sees
them, so your next plain `agent-browser` command relaunches it again on a blank
page. Take that capture last, after your interaction and owner-width captures,
or prepare the page again afterwards. To interact at the other width, the
helper prints the `AGENT_BROWSER_EXECUTABLE_PATH` value it launched with; give
your own `agent-browser` commands that value until you return to the owner's
width. That is the one exception to keeping `AGENT_BROWSER_*` unchanged above:
the printed value matches the browser the helper left running. Use the
separate session below if you do not need to interact.

To capture another device width without touching the shared session, run the
helper in a throwaway session of its own; it signs that session in, and this
chat's page, scroll position and launch settings stay as they were:

```bash
OTHER_SESSION="${AGENT_BROWSER_SESSION:?}-phone"
OTHER_PROFILE="${TMPDIR:?}/agent-browser-$OTHER_SESSION"
AGENT_BROWSER_SESSION="$OTHER_SESSION" AGENT_BROWSER_PROFILE="$OTHER_PROFILE" \
  VIEWPORT_WIDTH=390 VIEWPORT_HEIGHT=844 \
  bash "$SCRIPTS_DIR/agent-screenshot.sh" <route> <out.png>
AGENT_BROWSER_SESSION="$OTHER_SESSION" AGENT_BROWSER_PROFILE="$OTHER_PROFILE" agent-browser close
python3 "$SCRIPTS_DIR/agent_browser_session_reset.py" "$OTHER_PROFILE" \
  && rm -rf "$OTHER_PROFILE" "$OTHER_PROFILE.capture.lock"
```

It opens the route fresh, so it captures a page state you can reach by URL.

Core moves once a page is open: `set viewport "$VIEWPORT_WIDTH" "$VIEWPORT_HEIGHT" "$VIEWPORT_PIXEL_RATIO"` (the helper sets the complete geometry for you; needed when driving raw non-Möbius pages), `snapshot` (a11y tree with `@eN` refs), `click/fill/type @eN`, `wait` (on a signal — `wait @eN` / `--text` / `--fn` / `--url` — not a guessed duration), `batch "cmd1" "cmd2"` (ordered, fewer round-trips), `diff snapshot` / `diff screenshot --baseline <before>.png`.

**Write a shareable image once, at its final home.** Any screenshot, render,
crop, montage, or other raster image you intend to embed in your reply must be
created directly under `/data/chats/$CHAT_ID/media/`, not created in `/tmp` and
copied afterward. The chat can preview raster files you inspect under `/tmp`
inside the protected tool activity, but temporary files still cannot be used as
durable message embeds. Mint a unique final path before the producing command:

```bash
MEDIA_DIR="/data/chats/$CHAT_ID/media"
mkdir -p "$MEDIA_DIR"
OUT="$MEDIA_DIR/inspect-$(date +%s%N).png"
bash "$SCRIPTS_DIR/agent-screenshot.sh" --current-page <route> "$OUT"
```

`/tmp` remains correct for logs, diffs, test workspaces, disposable browser
warm-ups, and images you only need to inspect through `Read`/`view_image`. When
an external tool controls its own output location and you need to show that
image in your reply, publish the unavoidable pre-existing file once with
`publish_chat_image.py`; do not make `/tmp` the default for shareable images
you create yourself.

For textboxes, use `fill @eN "value"` directly. Do not split that into
`click`, `Control+A`, and a selector-less `type`; the extra commands add
round-trips and the final `type` has no target. **The Möbius chat composer is
the exception:** it places the caret at the end on focus and keeps a persisted
draft, so `fill` appends to the existing text and an empty `fill` does not
clear it. Drive the composer with `click @eN`, then `press Control+a`, then
`type` the new text (or `press Backspace` to clear). When a test needs a pause,
a bare leading `sleep N` is refused in this environment — use
`python3 -c "import time; time.sleep(N)"`. Batch independent operations
with stable selectors, then take one verification snapshot. A sequence of
React toggles is not independent when each click changes labels, disabled
states, or the rendered control tree: keep it in one shell tool call, but
re-snapshot between clicks and use the newly returned refs.

Inside a mini-app, activate buttons with `focus @eN` then `press Enter`: ref
clicks and hovers there can miss (details below). Switch into its opaque iframe
before taking the interaction snapshot rather than applying a parent-document
selector:

```bash
agent-browser snapshot -i -d 2
# Find: Iframe "<app name>" [ref=eN]
agent-browser frame @eN
agent-browser snapshot -i
# interact and re-snapshot in this frame
agent-browser frame main
```

The shallow parent snapshot creates the documented iframe ref while keeping
shell output small; the explicit frame context then exposes only the app's
interactive descendants. Use the ref rather than a CSS frame selector:
response-sandboxed opaque frames can be absent from the selector resolver even
when their browser frame and accessibility subtree are healthy. Do not weaken
the iframe sandbox. Re-snapshot after state changes and return to `frame main`
before checking shell state.

Frame quirks (`eval` scope, coordinates, ref clicks that miss, scrolling,
request timing and network credentials, press-and-hold and drag) are in
`visual-testing-advanced.md`.

`agent-browser wait --text` and `wait --fn` can observe the top-level document
rather than the opaque app iframe. For initial load, `preview_app.sh`'s
mounted-frame gate proves the app's first render, not that its data has loaded:
an app with its own boot screen can be captured mid-boot. Poll a frame-scoped
snapshot until the boot text is gone, then re-capture with `--current-page`,
and never embed a boot-screen frame as evidence. For an in-app transition, do
not invent a CSS state class for a wait. Use a fresh iframe-scoped snapshot; when the app
has a known bounded animation, one matching bounded wait followed immediately
by that snapshot is preferable to a 25-second timeout.

Session gotchas:

- **The default session uses a persistent per-chat browser profile**, so
  in-page UI state — open disclosures, scroll positions, entered drafts —
  survives from earlier turns and sessions. A control may already be in the
  state a fresh page would not have, and a blind first click toggles it the
  wrong way. Read the control's current state from a snapshot (for example
  `aria-expanded`) before toggling or measuring, rather than assuming the
  pristine default.
- **With agent-browser 0.38+, surviving elements keep their `@eN` refs across same-document changes.** Replaced elements and navigated documents/frames invalidate refs. Take a fresh snapshot after a transition rather than assuming the old target survived. For repeated targets, use a selector only when its matching DOM attribute or structure is verified in the current DOM or source; otherwise re-snapshot and use a fresh ref. A quoted control name in a snapshot is an accessible name, not evidence that a matching DOM attribute exists. `:has-text()` silently no-ops.
- **`✓ Done` only confirms dispatch, not state change** — the CLI returns it the instant the command reaches Chromium, not after the UI changed. Verify with `snapshot` or a screenshot after any click meant to transition UI.
- **Keep screenshots purposeful** — retain the first useful render, a materially changed or error state, and the final evidence. A loader, drawer transition, or near-identical recapture is not a partner-visible milestone.

## Share screenshot evidence with the partner

**This applies to EVERY turn that captures a screenshot** — debugging, audits, app reviews, investigations — not just builds. If you describe what a screenshot shows, the embed must precede the description in the same message.

**Served before spoken.** Before emitting an image embed, the exact file must
already exist under the chat's served `media/` directory. Confirm that it is
non-empty and that its authenticated `/api/chats/<chat-id>/media/<name>` URL
returns `200` with an image content type. Never post an embed first and copy or
verify the file in a later tool call: the client fetches immediately and may
retain the broken result.

Loading a PNG into your vision (`Read` on Claude, `view_image` on Codex) lets YOU inspect it. The partner sees ONLY your text plus any `![caption](/api/chats/$CHAT_ID/media/<name>.png)` embeds you explicitly write. The failure mode: you view it, describe it ("the grid rendered beautifully"), but never embed — so the partner trusts an unverified claim. Pattern:

1. Capture with the `screenshot` tool: the file lands in the chat's served media dir and the result carries the image itself **plus a ready-to-paste `![screenshot](/api/chats/…)` embed line**, so steps 2–3 are already done for it. For an already-open Möbius state, mint the unique final media path first and run `agent-screenshot.sh --current-page` with it; reserve raw `agent-browser screenshot "$OUT"` for non-Möbius pages. For an upload or unavoidable pre-existing tool output, publish the exact file with `publish_chat_image.py`. Only files under `media/` embed in replies; `/tmp` images preview only inside their protected tool activity.
2. `Bash`: verify the final media file and authenticated response as above.
3. `Read` / `view_image`: inspect that final media file.
4. **Text** (same message, BEFORE interpreting): paste the verified embed with a meaningful caption, `![Meaningful caption](/api/chats/<resolved-chat-id>/media/<name>.png)`, then add a short explanation. Use the authenticated, relative `/api/` path, not a raw clickable protected URL; never put access tokens or signed query strings in links. The path must carry the resolved chat id; a literal `$CHAT_ID` only expands in Bash, never in markdown.
5. Continue.

**If you've seen the app working, the partner should too.** Embed first renders (even broken ones — they let the partner redirect early), major visual changes, working interactions, and especially error/unexpected-state screenshots. Near-identical verification frames can be skipped (judgment call). For structural questions ("does button X exist?"), `snapshot` is enough.

**When the partner reported the bug, reproduce THEIR exact conditions — a proxy that passes is not "fixed."** A headless screenshot settles the DOM but can't exercise a device/PWA-only failure (mobile keyboard, OS gesture bar, scroll-pin, a stale service-worker bundle across a rebuild); `agent-browser` scrolls programmatically, not like a thumb. A happy-path render also doesn't prove a data-driven app is fine — the defect usually lives on the empty/partial/error path (an all-or-nothing fetch that blanks the view). Most *data*-state failures you CAN reproduce headlessly, by seeding that empty/partial/error state first and then screenshotting; only the genuinely device-only classes need their device. When it is one of those, say what you verified and what still needs their device — and don't write "fixed" (a local "tests green" is not "validated").

### Phone-screen acceptance

Before calling a phone-layout change done, check:

- **Focused fields:** focus each changed input at the phone width; it stays
  visible and the page does not jump. Headless capture opens no on-screen
  keyboard, so keyboard behaviour itself needs a physical device.
- **Measure movement, not looks:** read the moving element's position before
  and after the interaction (`agent-browser get box <sel>`) and report both
  numbers; a screenshot that "looks right" can hide a shift.
- **Native controls:** date, time and dropdown inputs are drawn by the
  browser, and the capture is desktop headless Chromium at a narrow width, so
  they do not look as they do on a phone (the iOS and Android pickers differ
  again). A capture cannot show a clipped or misaligned native control; give
  such a control explicit styling you can verify, and say a real device still
  needs to check it.
- **Label the evidence:** say whether each result came from an emulated phone
  width (the separate session above) or a physical device.

## Light and dark

An app must read in both themes, but captures render the owner's current
theme only, and there is no ephemeral theme switch yet. Do not flip the
owner's theme to check the other mode: the toggle is a saved owner setting
that reaches their other sessions. Browser colour-scheme emulation
(`--color-scheme`, `set media`) is not a substitute either: the shell and app
frames follow the owner's saved mode, not the OS preference.

Check the other theme from source instead: every UI colour comes from a theme
token, text and links use `--text`/`--muted` (never an accent colour; links
are underlined), buttons and selection use the neutral roles the component
catalog shows (`var(--btn-fill, var(--surface-2))`), and no hardcoded chrome
colour assumes one mode (derive a custom domain palette from the tokens, for
example with `color-mix()` against `--bg` or `--text`). In the closeout, say which theme
was rendered and that the other was checked in source only.

## Efficient inspection with agent-browser 0.38+

Use `snapshot --delta` for repeated structural inspection: the first response
is a baseline and later responses contain changes. Use `snapshot --delta --full` when a fresh
baseline is needed. This is not a replacement for rendered verification.
Take fewer, purposeful captures rather than many near-identical ones.
A timed-out `--current-page` capture cleans up its poisoned browser but cannot
restore injected CSS or unsaved page state; prepare that state again explicitly.

Which browser runs, and the full-Chrome recipe: `visual-testing-advanced.md`.

## Close the browser session when you are done

`agent-browser` leaves its browser process tree alive after the turn. Close the
session in the same turn you finish visual work; do not retain it in case of a
follow-up. If it cannot close cleanly, name the profile
(`/data/agent-browser-profiles/chat-<chat-id>`) for the next agent. When graceful close fails, use
`python3 "$SCRIPTS_DIR/agent_browser_session_reset.py" "$AGENT_BROWSER_PROFILE"`.
The shared lifecycle owner verifies exact process identities, includes orphan
Chrome/helpers, and refuses uncertain ownership. Never use `pkill -f`.

Never run `agent-browser close --all`: every chat on this server shares one
session directory, so it closes other chats' browsers too. A second browser
doubles memory, so work in the chat's own session. If a task truly needs
another session, put its profile under `$TMPDIR`, never in
`/data/agent-browser-profiles/`, and close it in the same turn.
