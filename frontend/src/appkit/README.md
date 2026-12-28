# @mobius/ui — the Möbius UI Kit for mini-apps

```jsx
import { AppShell, AppHeader, Button, Card, SearchField, ListRow, EmptyState } from '@mobius/ui'
```

## How it reaches an app

- **Source:** this folder. `npm run runtime:build` (scripts/build-runtime.mjs; `runtime:check` in CI)
  writes `public/mobius-ui.js`, with React and the SDK icons left as bare imports.
- **Compile:** the app compiler aliases `@mobius/ui` to that file
  (`backend/app/app_compile_contract.py`, `mobius_ui_path()`), so the kit is
  bundled into the app's single module. The frame fetches nothing at run time,
  and the iframe sandbox, CSP, permissions and offline behaviour stay as they
  are.
- **Updates:** a kit change reaches an app at its next apply (apply now counts
  a different compiled bundle as a change). To move every installed app at
  once, raise `COMPILED_RUNTIME_ARTIFACT_REVISION`; boot recompiles them.
- **Version:** `VERSION` (exported) and `data-version` on `<style id="mobius-ui">`.
  Raise the minor number for a new part or prop, the major one for a removed
  or renamed prop. An app compiled against an older kit keeps working: it
  carries its own copy until it is rebuilt.
- **Look:** colours are the live theme's variables (`--bg`, `--surface`,
  `--text`, `--btn-fill`, `--sel-fill`, `--accent`…), so a theme change
  re-colours an open kit app. Shapes, space and type read the `--m-` tokens,
  which the frame defines with the shell's values (`public/app-frame.html`;
  `scripts/check-app-frame-tokens.mjs` keeps them equal to `src/index.css`).
- **Overrides:** the kit's stylesheet is unlayered and sits before the app's
  styles, so an app rule of the same weight wins. Add a class next to the
  `m-` class to adjust a part; do not copy it.
- **Check:** `validate-app.py` prints `[WARN ] ui:` lines for hand-built kit
  parts, raw colours, text under 12px and the Sparkle mark (it means the
  agent is thinking). Mark a deliberate exception with `mobius-ui: allow`.

## Parts

Every part takes `className`; the ones built on one element pass other props to it.

### Layout
| Part | Props |
|---|---|
| `AppShell` | `header`, `bottomNav`, `width` (`read`/`wide`/`full`), `children`, `bodyClassName`, `bodyRef`. Root of the app, holds the toast region. |
| `AppHeader` | `title`, `subtitle`, `icon` (34px slot), `actions`, `as` (h1), children = a row below that stays in place (tabs, search). Title at 62px from the edge. A screen opened from another one gives `back={{ label, onClick }}` instead of a title, and starts its content with `<PageHeader large>`. |
| `PageHeader` | `title`, `description`, `actions`, `as` (h2). `large`: the 28px h1 of a screen under `AppHeader`'s `back`, with an optional `icon` beside it. |
| `ContentContainer` | The column of `AppShell`'s `width`. Edge 16, 24 from 521px. |
| `Section` | `title`, `description`, `actions` |
| `Stack` | `direction` (`column`), `gap` 0–8 (× 4px), `align`, `justify`, `as`. A column stretches its children, buttons too; `align="start"` keeps their own width. |
| `Grid` | `min` column width (160), `gap` |
| `SplitPane` | `side`, `show` (`main`/`side` when narrow), `sideWidth` (320) |
| `Toolbar` | `label`; `Toolbar.Spacer` pushes the rest to the end |
| `BottomNavigation` | `items` `[{ id, label, icon }]`, `value`, `onChange(id)`, `label` |

### Controls
| Part | Props |
|---|---|
| `Button` | `variant` `filled`/`outline`/`ghost`/`strong`, `color` (`danger`), `size` `sm`/`md`/`lg`, `block`, `loading`, `icon`, `iconEnd`, `href` |
| `IconButton` | `label` (required, also the tooltip), `icon`, `variant` (`ghost`), `size` |
| `Field` | `label`, `hint`, `error`; wires id, `aria-describedby`, `aria-invalid` to its child. Holds one control. |
| `Input`, `Textarea` | native props; 16px on touch so phones do not zoom |
| `Select` | `options` `[{ value, label }]` or `<option>` children |
| `SearchField` | `value` + `onChange(text)` or `defaultValue`, `onClear`, `clearLabel`, `placeholder`, `label`. Escape clears. |
| `Checkbox` | `label`, `description` |
| `RadioGroup` / `Radio` | group: `label`, `name`, `value`/`defaultValue`, `onChange`, `disabled`; radio: `value`, `label`, `description` |
| `Switch` | `checked`/`defaultChecked`, `onChange(bool)`, `label`, `description` |
| `Slider` | `min`, `max`, `step`, `value`/`defaultValue`, `onChange(number)` |
| `SegmentedControl` | `options` `[{ value, label, title, disabled }]`, `value`, `onChange`, `label`, `block`, `disabled` |
| `Tabs` / `Tab` / `TabPanel` | `value`, `onChange`, `label`; a tab takes `title` and `aria-label`; arrows, Home and End move between tabs. `TabPanel` stands inside `Tabs`. With tabs in `AppHeader`, give `idPrefix` and mark the content yourself: `role="tabpanel"`, `id` = `prefix-panel-value`, `aria-labelledby` = `prefix-tab-value`, with `encodeURIComponent(value)` for the value. |

### Content
| Part | Props |
|---|---|
| `Card` | `title`, `onClick` (whole card is one button), `selected`, `disabled`, `variant`. Words with values or bold parts in them stay one text block. |
| `List` / `ListRow` | list: `inset`, `label`; row: `title`, `subtitle`, `lead`, `trail`, `chevron`, `onClick`/`href`, `selected`, `current`, `disabled`, `wrap`, `action` (a control of its own beside the row, e.g. `Switch`) |
| `Avatar` | `name` (initials), `src`, `size` (32) |
| `AppIcon` | `name`, `src`, `size` (40) |
| `Badge` | `tone` `count`/`success`/`warning`/`danger` |
| `StatusIndicator` | `state` `idle`/`running`/`waiting`/`success`/`error`, `label`. Always a word with the dot. |
| `Divider` | `orientation` |
| `Table` | `columns` `[{ key, label, numeric, render }]`, `rows`, `caption`, `empty` |
| `CodeBlock` | `code`, `language`, `title`, `copy` |
| `FilePreview` | `name`, `size` (bytes), `src`, `meta`, `actions` |

### Overlays
| Part | Props |
|---|---|
| `Modal` | `open`, `onClose`, `title`, `footer`, `placement` `auto` (sheet under 520px)/`center`/`bottom`, `width`, `initialFocus`, `dismissible`, `label` (a name when there is no `title`). Native `<dialog>`: focus stays inside, Escape and the shell's Back close, focus returns unless the app moved it. Do not add a `nav.open` of your own for it. Without `onClose` (work in progress) it stays open and its × is disabled. |
| `BottomSheet` | `Modal` from the bottom |
| `ConfirmDialog` | `open`, `title`, `message`, `confirmLabel`, `cancelLabel`, `tone` (`danger`), `onConfirm`, `onCancel`, `busy`, `label`. Cancel has focus first. |
| `Popover` | `open`, `onClose`, `anchorRef` or `point`, `align`, `label`, `role`. Takes focus when it opens; opens above a dialog when its anchor is in one. |
| `DropdownMenu` | `trigger` (an element), `items` `[{ id, label, icon, onSelect, danger, disabled } \| { separator: true }]`, `label`, `align` |
| `ContextMenu` | `items`, `label`; right click, long press, Shift+F10 |
| `Tooltip` | `content`; on hover and keyboard focus only. Centred under its button, above it at the bottom of the frame. |

### Feedback
| Part | Props |
|---|---|
| `useToast()` | `show(text, { tone, action: { label, onClick }, timeout })`, `dismiss(id)`; inside `AppShell` (or `ToastProvider`). `timeout` is in milliseconds; `0` keeps the toast until it is dismissed. Shown above an open dialog; waits while it is hovered or focused. |
| `Banner` | `tone`, `action`, `onDismiss`, `dismissLabel` |
| `Alert` | `tone` `info`/`success`/`warning`/`danger`, `title`, `actions` |
| `Spinner` | `size`, `label` |
| `Skeleton` | `width`, `height`, `radius` |
| `ProgressBar` | `value` 0–100 (none: indeterminate), `label` |
| `EmptyState` | `title`, `icon`, `actions`, children (one line of help) |
| `ErrorState` | `title`, `onRetry`, `retryLabel`, `actions` |
| `LoadingState` | `label` |

States drawn by every interactive part: hover (pointer devices only),
pressed, selected, `:focus-visible` ring, disabled, loading, error. Reduced
motion turns movement into an instant change; forced colours keep edges.
