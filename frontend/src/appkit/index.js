/* @mobius/ui — the Möbius UI Kit for mini-apps.
   `import { AppShell, AppHeader, Button, Card, SearchField, ListRow, EmptyState } from '@mobius/ui'`
   The compiler bundles this module into every app that imports it (it is an
   alias, like `mobius-runtime`), so the frame never fetches code. Colours come
   from the live theme variables Möbius writes into the frame, so a theme
   change re-colours an open kit app without touching its code; shapes, space
   and type read the --m- tokens. See README.md in this folder for the API. */
import { ensureStyles, VERSION } from './internal.js'

ensureStyles()

export { VERSION, ensureStyles }
export { KIT_CSS } from './styles.js'
export { AppShell, AppHeader, PageHeader, ContentContainer, Section, Stack, Grid } from './layout.jsx'
export { Button, IconButton, Field, Input, Textarea, SearchField, Select, Checkbox, RadioGroup, Radio, Switch, Slider, SegmentedControl, Tabs, Tab, TabPanel } from './controls.jsx'
export { Card, List, ListRow, AppIcon, Badge, StatusIndicator } from './content.jsx'
export { Modal, BottomSheet, ConfirmDialog, Popover, DropdownMenu, ContextMenu, Tooltip } from './overlays.jsx'
export { Alert, Spinner, EmptyState, ErrorState, LoadingState } from './feedback.jsx'

/* The component list, for a catalogue and checks. */
export const COMPONENTS = {
  layout: ['AppShell', 'AppHeader', 'PageHeader', 'ContentContainer', 'Section', 'Stack', 'Grid'],
  controls: ['Button', 'IconButton', 'Field', 'Input', 'Textarea', 'SearchField', 'Select', 'Checkbox', 'RadioGroup', 'Radio', 'Switch', 'Slider', 'SegmentedControl', 'Tabs'],
  content: ['Card', 'List', 'ListRow', 'AppIcon', 'Badge', 'StatusIndicator'],
  overlays: ['Modal', 'ConfirmDialog', 'BottomSheet', 'Popover', 'DropdownMenu', 'ContextMenu', 'Tooltip'],
  feedback: ['Alert', 'Spinner', 'EmptyState', 'ErrorState', 'LoadingState'],
}
