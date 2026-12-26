# @mobius/ui — the Möbius UI Kit for mini-apps

```jsx
import { AppShell, AppHeader, Button } from '@mobius/ui'
```

## How it reaches an app

- **Source:** this folder. `npm run runtime:build` (scripts/build-runtime.mjs; `runtime:check` in CI)
  writes `public/mobius-ui.js`, with React and the SDK icons left as bare imports.
- **Compile:** the app compiler aliases `@mobius/ui` to that file
  (`backend/app/app_compile_contract.py`, `mobius_ui_path()`), so the kit is
  bundled into the app's single module. The frame fetches nothing at run time,
  and the iframe sandbox, CSP, permissions and offline behaviour stay as they
  are.
- **Updates:** a kit change reaches an app at its next apply. To move every installed app at
  once, raise `COMPILED_RUNTIME_ARTIFACT_REVISION`; boot recompiles them.
- **Version:** `VERSION` (exported) and `data-version` on `<style id="mobius-ui">`.
  Raise the minor number for a new part or prop, the major one for a removed
  or renamed prop. An app compiled against an older kit keeps working: it
  carries its own copy until it is rebuilt.
- **Look:** colours are the live theme's variables (`--bg`, `--surface`,
  `--text`, `--btn-fill`, `--sel-fill`, `--accent`…), so a theme change
  re-colours an open kit app. Shapes, space and type read the `--m-` tokens;
  each read carries the shell's value as its fallback.
- **Overrides:** the kit's stylesheet is unlayered and sits before the app's
  styles, so an app rule of the same weight wins. Add a class next to the
  `m-` class to adjust a part; do not copy it.

## Parts

Every part takes `className` and passes other props to its element.

### Layout
| Part | Props |
|---|---|
| `AppShell` | `header`, `width` (`read`/`wide`/`full`), `children`, `bodyClassName`, `bodyRef`. Root of the app. |
| `AppHeader` | `title`, `subtitle`, `icon` (34px slot), `actions`, `as` (h1), children = a row below that stays in place (tabs, search). Title at 62px from the edge. A screen opened from another one gives `back={{ label, onClick }}` instead of a title, and starts its content with `<PageHeader large>`. |
| `PageHeader` | `title`, `description`, `actions`, `as` (h2). `large`: the 28px h1 of a screen under `AppHeader`'s `back`, with an optional `icon` beside it. |
| `ContentContainer` | The column of `AppShell`'s `width`. Edge 16, 24 from 521px. |
| `Section` | `title`, `description`, `actions` |
| `Stack` | `direction` (`column`), `gap` 0–8 (× 4px), `align`, `justify`, `as` |
| `Grid` | `min` column width (160), `gap` |

### Controls
| Part | Props |
|---|---|
| `Button` | `variant` `filled`/`outline`/`ghost`/`strong`, `color` (`danger`), `size` `sm`/`md`/`lg`, `block`, `loading`, `icon`, `iconEnd`, `href` |
| `IconButton` | `label` (required, also the tooltip), `icon`, `variant` (`ghost`), `size` |

### Feedback
| Part | Props |
|---|---|
| `Spinner` | `size`, `label` |

States drawn by every interactive part: hover (pointer devices only),
pressed, selected, `:focus-visible` ring, disabled, loading, error. Reduced
motion turns movement into an instant change; forced colours keep edges.
