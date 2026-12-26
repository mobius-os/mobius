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
export { AppShell, AppHeader, PageHeader, ContentContainer, Section, Stack, Grid, SplitPane, Toolbar, BottomNavigation } from './layout.jsx'
export { Button, IconButton, Field, Input, Textarea, SearchField, Select, Checkbox, RadioGroup, Radio, Switch, Slider, SegmentedControl, Tabs, Tab, TabPanel } from './controls.jsx'
export { Card, List, ListRow, Avatar, AppIcon, Badge, StatusIndicator, Divider, Table, CodeBlock, FilePreview } from './content.jsx'
export { Modal, BottomSheet, ConfirmDialog, Popover, DropdownMenu, ContextMenu, Tooltip } from './overlays.jsx'
export { Toast, ToastProvider, useToast, Banner, Alert, Spinner, Skeleton, ProgressBar, EmptyState, ErrorState, LoadingState } from './feedback.jsx'

/* The component list, for the Design System catalogue and the UI check. */
export const COMPONENTS = {
  layout: ['AppShell', 'AppHeader', 'PageHeader', 'ContentContainer', 'Section', 'Stack', 'Grid', 'SplitPane', 'BottomNavigation', 'Toolbar'],
  controls: ['Button', 'IconButton', 'Field', 'Input', 'Textarea', 'SearchField', 'Select', 'Checkbox', 'RadioGroup', 'Radio', 'Switch', 'Slider', 'SegmentedControl', 'Tabs'],
  content: ['Card', 'List', 'ListRow', 'Avatar', 'AppIcon', 'Badge', 'StatusIndicator', 'Divider', 'Table', 'CodeBlock', 'FilePreview'],
  overlays: ['Modal', 'ConfirmDialog', 'BottomSheet', 'Popover', 'DropdownMenu', 'ContextMenu', 'Tooltip'],
  feedback: ['Toast', 'Banner', 'Alert', 'Spinner', 'Skeleton', 'ProgressBar', 'EmptyState', 'ErrorState', 'LoadingState'],
}
