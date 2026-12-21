# Visual testing: advanced browser recipes

Extension of `visual-testing.md`; read that first. Covers pointer, scroll and
network work inside app frames, older chat pages, hidden pages, font fidelity
and full Chrome. Read it when `visual-testing.md` sends you here.

## Hidden pages and fonts

A hidden page (a background tab or minimized window) cannot paint, so a
capture never waits on one: a normal capture relaunches the browser once, and
`--current-page` stops and tells you to close the other tabs and select the
page with `agent-browser tab <id>`.

Font fidelity: if the container's fontconfig lacks a sans-serif alias (a fresh
container before setup restores it), generic `sans-serif`/`system-ui` stacks
resolve to a monospace face in captures even though the owner's devices render
them correctly. When verifying typography, put a concrete proportional family
(for example `'Liberation Sans', Arial`) ahead of the generics, or check
`fc-match sans-serif` before trusting the rendered face.

## Frames, pointers, scrolling and network

The frame context scopes refs and snapshots, not everything:

- `eval` always runs in the shell document, even after `frame @eN`. Read app
  state from a frame-scoped `snapshot` instead.
- Raw `mouse` commands use page coordinates and do reach the app, but
  `get box` inside the frame reports frame-relative coordinates. Passing those
  to `mouse move` misses the target.
- Ref-based `click`/`hover @eN` inside an app iframe can also miss: the
  computed point is shifted by the iframe's own page offset at wide viewports,
  so the click is refused as "covered by" another element (including a
  frame-internal overlay such as a modal sheet's scrim) or lands on the wrong
  element — even after a `✓ Done`. Prefer `focus @eN` + `press Enter`/`Space`
  for buttons and `fill`/`select` for inputs when interacting inside an app
  iframe; use pointer clicks there only when a keyboard path genuinely cannot
  trigger the behavior. When a real pointer is needed (press-and-hold, drag,
  hover menu), run the helper once on `/apps/<slug>/` (it signs this chat's
  browser in) and drive that page with raw `agent-browser`: the app frame fills
  the page there, and pointer clicks have landed on it. Check the result with a
  snapshot.
- To scroll, use `scroll <dir>` or `scrollintoview <sel>`; `mouse wheel`
  dispatches at (0,0) regardless of any prior `mouse move`, so it scrolls the
  page, not the element under the pointer. For an inner scroller that neither
  command reaches, dispatch a CDP `Input.dispatchMouseEvent` wheel at the
  element's coordinates via `get cdp-url`.
- A long chat opens on its newest messages (one page of about 20). Older pages
  load only after a real wheel, scroll-key, touch or pointer event on the
  transcript (`.chat__scroll`); `scrollTop = 0`, `scroll up` and
  `scrollintoview` move the view without one, so nothing older ever appears.
  To see an older card rendered, send a CDP `Input.dispatchMouseEvent` wheel
  (via `get cdp-url`) at a point inside the transcript, whose box is
  `get box .chat__scroll`. Start from a scroll position below the top so the
  view actually moves (a wheel at the very top moves nothing and loads
  nothing), and wait for the page; each burst loads one older page. To read
  older messages as data, use `mapi "/api/chats/$CHAT_ID?limit=500"`.
- To time an app's own requests, `eval` cannot help (it runs in the shell,
  not the sandboxed frame), but the browser's network log sees both:
  `agent-browser network har start --content none`, open or reload the app,
  wait for its data, then `agent-browser network har stop "$TMPDIR/app.har"`.
  Each entry's `time` (ms) and `startedDateTime` cover the app's
  `/api/apps/<id>/frame`, `/module` and its proxied fetches. Handle the HAR
  as the next point says.
- **Network output contains credentials.** A HAR, `network request <id>` and
  raw `network requests` output can include `Authorization` and `Cookie`
  header values, tokens in URLs, and request and response bodies (the shell's
  `/api/auth/app-token` reply is a bearer token), and anything printed lands in
  the transcript. For timings and statuses, record without bodies
  (`agent-browser network har start --content none`, then `network har stop
  "$TMPDIR/app.har"`); keep a HAR in `$TMPDIR` and never share or commit it.
  Never print it whole or `cat`/`grep` it; summarize it instead, keeping each
  URL's path and only the names of headers sent:

```bash
python3 -I - "$TMPDIR/app.har" <<'EOF'
import json, sys, urllib.parse
for e in json.load(open(sys.argv[1]))["log"]["entries"]:
  r = e["request"]
  names = ",".join(sorted({h["name"].lower() for h in r["headers"]}))
  print(r["method"], e["response"]["status"], round(e["time"]), "ms",
        urllib.parse.urlsplit(r["url"]).path, "headers:", names)
EOF
```

For press-and-hold or drag, let a ref place the pointer, then press (on the
standalone page; in a shell frame the hover shares the offset shift above):

```bash
agent-browser hover @eN    # an app ref from the frame snapshot
agent-browser mouse down
agent-browser wait 800
agent-browser mouse up
```

For a canvas point with no ref, add the in-frame offset to the iframe's own
page box, read with `get box` on the iframe ref from `frame main`.

## Which browser runs

On amd64 images agent-browser uses Chrome for Testing's **headless shell** by
default: Chrome's rendering engine without the full browser, light enough for
a 1 GB server. It covers the screenshot tool, app frames, snapshots, clicks,
scripts, PDF output, offline mode, and tabs. arm64 images use Debian's
Chromium instead.

Full Chrome stays installed for what only it does: browser extensions and
full-browser features such as its built-in PDF viewer. It needs roughly
500 MB on top of the server and agents, so check the container limit first
with `cat /sys/fs/cgroup/memory.max` (`max` means unlimited). **Below 2 GiB
(2147483648), do not start it:** it thrashes memory, times out, and slows
every other chat. Tell the owner plainly that the task needs full Chrome,
how much memory their server has, that full Chrome needs about 500 MB of it,
and that raising the server's memory to 2 GB would make it possible. Keep
using the default browser for everything else. If the owner still asks you
to try, warn once, then proceed.

This recipe is for amd64 only: arm64 images have no separate full Chrome,
and their default Chromium already is the full browser. Use full Chrome
in its own session with a throwaway profile named after that session, so the
default session keeps its identity and no other session shares the profile.
Shell state does not carry between commands, so start every command that uses
full Chrome, including the cleanup, with these definitions. They always
resolve to the same session and profile, and stop with an error if a value is
missing:

```bash
FULL_CHROME="$(ls -d /opt/agent-browser/browsers/chrome-*/chrome | head -n 1)"
FULL_SESSION="${AGENT_BROWSER_SESSION:?}-full"
FULL_PROFILE="${TMPDIR:?}/agent-browser-$FULL_SESSION"
full() {
  AGENT_BROWSER_SESSION="$FULL_SESSION" \
  AGENT_BROWSER_PROFILE="$FULL_PROFILE" \
  AGENT_BROWSER_EXECUTABLE_PATH="${FULL_CHROME:?}" agent-browser "$@"
}
```

Then use it, for example `full open <url>`. When done, close it, confirm
nothing still uses the profile, then delete the profile (after the same
definitions):

```bash
full close
python3 "$SCRIPTS_DIR/agent_browser_session_reset.py" "${FULL_PROFILE:?}" && rm -rf "$FULL_PROFILE"
```

If `full close` hangs, stop it and run only the reset line. If the reset
fails, leave the profile in place and name its path for the next agent.
