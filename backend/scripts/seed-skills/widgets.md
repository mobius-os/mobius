# Home-screen widgets

Read this when the owner asks for a home-screen widget, a phone widget, or something to tap or glance at on their phone's home screen (a game, a tracker, a countdown, a shortcut). A widget is a small JSON document: the Möbius Android app ships one generic renderer, so a new widget never needs an app update. You write the spec, test-run it, save it, and show it in the chat, where the owner can play with it and add it to the home screen.

---

## What a widget can and cannot be

- **Taps only, one turn per tap.** Each tap calls the script once and redraws. There is no long press, swipe, typing, animation, sound or background work. Turn-based games and one-tap trackers fit; action games, text entry and anything that must move by itself do not.
- **No network of its own.** A widget's script sees no network, no workspace data and no other widget. It knows its own state, the time, the widget size and, if it names one, a **data source**: live numbers the Möbius server computes (see Live data below). Data no source provides (calendar, weather, messages) is not something to fake: say so plainly, and offer adding a source as a platform change.
- **Small.** Sizes are `small` (about 150×150 dp), `medium` (about 320×150) and `large` (about 320×320). See Limits below.
- **Android only for now.** Adding to the home screen works in the Möbius Android app. In a browser the chat preview still works, and the owner adds the widget later from the phone.

When a request does not fit, say what would change and offer the nearest version that does (for example, flags by a mode toggle instead of a long press).

## Workflow

1. **Start from the closest example** in `/data/platform/backend/app/widgets/examples/`: `minesweeper.json` (8×8 grid, a mode toggle, game over), `tic-tac-toe.json` (3×3 grid, the phone answers each move), `habit-streak.json` (a daily tap, dates, small and medium layouts) and `new-year-countdown.json` (no taps, a live timer, an hourly refresh). The full contract is `/data/platform/backend/app/widgets/spec-v1.schema.json`.
2. **Write the spec** to `$TMPDIR/<id>.json`. Pick an id (lowercase, dashes) that names the widget; reusing an id replaces that widget. Keep the script in its own `$TMPDIR/<id>.js` while you work and embed it, rather than hand-escaping JavaScript inside JSON:

   ```bash
   python3 -c 'import json,sys; s=json.load(open(sys.argv[1])); s["script"]=open(sys.argv[2]).read(); json.dump(s, open(sys.argv[1],"w"), indent=2, ensure_ascii=False)' "$TMPDIR/<id>.json" "$TMPDIR/<id>.js"
   ```
   For live data, fetch the source's current value to test with (see Live data): `mapi "/api/widget-sources/<source>?<params>" | python3 -c 'import json,sys; json.dump(json.load(sys.stdin)["data"], sys.stdout)' > "$TMPDIR/<id>-data.json"`.
3. **Test-run it** until it says OK (with live data, add `--now=<the value's at> --data-file="$TMPDIR/<id>-data.json"`; the check then also draws each layout without data):

   ```bash
   node /data/platform/backend/app/widgets/cli.js check --text < "$TMPDIR/<id>.json"
   ```

   This validates the spec, draws every layout as a rough text picture (grid cells show their label, `□` when empty and tappable, `·` when empty and not; a timer shows what it reads), plays three random games of 40 taps per size, and shows the view a day later when it changes. It runs at the real time in this machine's zone; add `--tz=<minutes east of UTC>` (the owner's offset, e.g. `-300` for New York in winter) and `--now=<epoch ms>` to check another moment. Read the picture: it is how you see the layout. Then play the real use case and check that the state and the picture are right:

   ```bash
   python3 -c 'import json,sys; print(json.dumps({"spec": json.load(open(sys.argv[1])), "ctx": {"tzOffset": -300, "size": "medium"},
     "steps": [{"tap": "r1c1"}, {"tap": "New game"}, {"ctx": {"now": 1798750800000}}, {"action": {"name": "play", "args": {"i": 4}}}]}))' "$TMPDIR/<id>.json" \
     | node /data/platform/backend/app/widgets/cli.js run --text
   ```

   A step taps a button by its label, taps a grid cell by position (`r0c0` is the top-left), sends `{"action": {...}}` (to test what `reduce` does with a tap the layout would not offer), or only views. The top-level `ctx` sets where the run starts; a step's `ctx` changes only the fields it names and carries over to later steps (`now` in epoch ms, `tzOffset` in minutes, `size`, `data` and `dataAt` for live data, so a step can make data arrive, change or go missing). A tap is looked up in what the widget shows at that step's time; tapping where there is no enabled button reports that nothing happens and leaves the state alone, as on the phone. Each step gets its own random seed (set `ctx.seed` to pin one); phones and the preview send a fresh seed with every call, so never rely on a fixed one. The text output names each step's local time and size and ends with its state; drop `--text` for full states and trees as JSON.
4. **Save it** (the server runs the same test run, with the source's real data now, and refuses a failing spec with its report):

   ```bash
   mapi -X PUT "/api/widgets/<id>" -H 'Content-Type: application/json' --data-binary @"$TMPDIR/<id>.json"
   ```

5. **Show it** in your reply with a block on its own:

   ````text
   ```mobius-widget
   {"id": "<id>"}
   ```
   ````

   The chat draws the saved widget live with a size switch, **Start over** and, in the Android app, **Add to home screen**. Tell the owner in one line how to play or use it. A revised spec (saved under the same id) shows in every block that names it; a phone that already has the widget keeps its own copy until the owner taps **Add to home screen** again.

Other routes: `GET /api/widgets` lists saved widgets, `GET /api/widgets/<id>` returns one, `DELETE /api/widgets/<id>` forgets one (phones keep their copy). Delete only when the owner asks.

## The spec

```json
{
  "spec": "mobius-widget/1",
  "id": "tic-tac-toe",
  "title": "Tic-tac-toe",
  "description": "Play X against the phone.",
  "layouts": { "small": { ... }, "large": { ... } },
  "script": "function init(ctx) {...} function reduce(state, action, ctx) {...} function view(state, ctx) {...}",
  "refresh": "none",
  "theme": { "accent": "#E8590C" }
}
```

Give a layout for each size that works. The phone uses the layout for the size the owner places, else the nearest smaller one, else the nearest larger one, and shows an error if that layout breaks the limits for the placed size. So a game with an 8×8 board offers only `large`.

### Layout nodes

Every node may have `if` (left out when false), `padding`, `background`, `shape` (`square`, `rounded`, `circle`) and `fill` (take an equal share of the parent's free space along its direction).

| type | fields |
| --- | --- |
| `column`, `row` | `children` (≤10) **or** `each` + `template` (repeat per array element; the template sees `item`, `index`), `gap`, `align` (cross axis: `start`, `center`, `end`), `justify` (main axis) |
| `box` | `children` drawn on top of each other, `align` (`topStart` … `center` … `bottomEnd`) |
| `text` | `text`, `style`, `color`, `align`, `maxLines` (1-6) |
| `button` | `label`, `action`, `style` (`filled`, `tonal`, `outline`, `plain`, `cell`), `color`, `textColor`, `enabled` |
| `grid` | `cells` (a binding to an array of rows, each an array of cell values), `cell` (template that sees `cell`, `row`, `col`), `gap`. Cells share the space equally; use `button` with `style: "cell"` for a tappable board. |
| `progress` | `value` (0-1), `kind` (`linear`, `circular`), `color` |
| `timer` | `target` (epoch ms), `direction` (`down`, `up`), `style`, `color`, `align`. Ticks every second by itself; no refresh needed. |
| `spacer` | `size`, or `fill: true` to push siblings apart |

Rows, columns, boxes and grids span their parent's cross axis; text, buttons, progress, timers and spacers follow `align`.

Tokens, never raw colours: colours `text`, `muted`, `accent`, `onAccent`, `surface`, `surfaceVariant`, `outline`, `danger`, `success`, `warning`, `transparent` (they follow the phone's light or dark mode; `theme.accent` replaces the accent); spacing `none`, `xs`, `sm`, `md`, `lg`; text styles `display`, `title`, `body`, `label`, `caption`, `mono`. Emoji in text are fine and are the way to show icons.

### Bindings

A value written `"{{path}}"` on its own takes the value itself (a number, a token, true/false, an array); `{{path}}` inside longer text is interpolated (missing and null read as empty). A path is a name from `view()`'s result or the template scope, then `.name` or `.0` steps: `{{cell.label}}`, `{{week.0.mark}}`. There are no expressions: compute everything in `view()`. Action `args` may bind too, which is how a cell tells `reduce` where it was tapped: `"action": {"name": "tap", "args": {"r": "{{cell.r}}", "c": "{{cell.c}}"}}`.

### The script

Plain JavaScript (a script, not a module), up to three functions:

- `init(ctx)` returns the first state (default `{}`).
- `reduce(state, action, ctx)` returns the next state after a tap. `action` is `{name, args}`. Return a new object; returning nothing keeps the state.
- `view(state, ctx)` returns the values bindings read (default: the state).

`ctx` is `{now, today, tzOffset, size, seed, platform, data, dataAt}`: `now` in epoch ms, `today` as `YYYY-MM-DD` in the phone's time zone (use it for daily habits), `tzOffset` in minutes east of UTC. `Date` is frozen at `ctx.now` and `Math.random` is seeded per call, so every step is reproducible. Nothing else exists: no network, storage, timers, console or host objects, and top-level variables are rebuilt for every call, so everything to remember goes in `state`. State is JSON of at most 16 KB, so keep history bounded (the habit example keeps 400 days). A call that throws keeps the previous state and shows the error; one that runs over its time limit is stopped.

`refresh` (`none`, `hourly`, `daily`) redraws the view without a tap, for widgets whose view depends on the date, the time or live data. `open: "/shell/?app=12"` on the spec or `{"open": "/path"}` as a button action opens the owner's workspace there.

### Live data

```json
"refresh": "hourly",
"data": { "source": "agent-usage", "params": { "days": 14, "provider": "claude" } }
```

`mapi /api/widget-sources` lists the sources, what each returns and its parameters; `mapi "/api/widget-sources/<name>?days=14"` shows its value now. The phone and the chat preview fetch the saved widget's value (`GET /api/widgets/<id>/data`) at each refresh and pass it in as `ctx.data`, with `ctx.dataAt` the epoch ms it was computed. Read it in `view` and derive everything there; never copy it into state.

- A widget with data must refresh `hourly` or `daily`: that is when it is fetched again.
- `ctx.data` is **null** before the first fetch, and stays at the last value while the phone is offline. The view must read well without it ("Waiting for…") and say when old numbers are stale (compare the data's own date with `ctx.today`, or show "updated" from `ctx.dataAt`). The check draws both.
- On the home screen, **Add to home screen** gives the phone a key that reads only that widget's data, so it refreshes with Möbius closed. Deleting the widget revokes its keys.
- Data is at most 16 KB, read-only, and holds only what its source computes. A new kind of data is a new source in the platform (`backend/app/widget_data.py`), not something a widget can fetch itself.

### Limits

| | small | medium | large |
| --- | --- | --- | --- |
| tappable elements (enabled buttons) | 16 | 32 | 72 |
| grid rows × columns | 4 × 4 | 4 × 8 | 8 × 8 |

Everywhere: at most 10 children per row or column after `each`, 200 nodes after expansion, 8 levels of nesting, 200 characters per text, a 32 KB script and a 64 KB spec. Disabled buttons do not count as tappable, so a revealed board cell should set `enabled` false.

## Design

- **Room:** a `small` widget holds about 3-4 rows (a big number, a caption, one row of controls); `medium` about 4 short rows beside a side column; `large` about 8-10. The test run checks limits, not crowding, so read its picture and cut before adding.
- **Charts:** there are no bars or plots. A history is rows of linear `progress` (one per day, ≤10) or a row of symbols (`●○`, `▁▃▅▇`) in text.
- **Spreading things out:** `justify` is only `start`, `center` or `end`; put a `spacer` with `fill: true` between items to push them apart.
- **Dates:** derive "today" from `ctx.today`, never from a stored day. `refresh: "daily"` redraws at least once a day but not exactly at midnight, so a view must already read correctly at any time of the next day (yesterday's count becomes history as soon as the view runs). The test run views the state left by a random game a day later; script a run across midnight too (a step with `ctx.now` the next day) for anything with history or trimming.

- One clear purpose per widget; the most important number or state in `display` or `title`, labels in `caption` and `muted`.
- Keep tap targets large: a board fills its widget, and controls sit in one header row.
- Show the outcome of every tap in the view (whose turn, score, done today ✓, game over) and offer a way to start again.
- Write it for the owner's own words: if they ask for "my reading habit", call it that.
