/** The first-paint budget follows static imports only; lazy chunks stay outside it. */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

import { DEFERRED_CHUNK_NAMES, staticClosure } from '../../../scripts/check-bundle-budget.mjs'

test('the first-paint closure follows minified static imports but not dynamic ones', () => {
  const chunks = {
    'assets/index-a1.js': 'import{a as e}from"./jsx-b2.js";import"./side-c3.js";const l=()=>import("./Shell-d4.js");',
    'assets/jsx-b2.js': 'export{x as a}from"./shared-e5.js";',
    'assets/side-c3.js': '',
    'assets/shared-e5.js': '',
    'assets/Shell-d4.js': 'import{r}from"./jsx-b2.js";const c=()=>import("./MarkdownComposer-f6.js");',
  }
  const closure = staticClosure(['assets/index-a1.js'], chunk => chunks[chunk])
  assert.deepEqual([...closure].sort(), ['assets/index-a1.js', 'assets/jsx-b2.js', 'assets/shared-e5.js', 'assets/side-c3.js'])
  const withShell = staticClosure(['assets/index-a1.js', 'assets/Shell-d4.js'], chunk => chunks[chunk])
  assert.equal(withShell.has('assets/MarkdownComposer-f6.js'), false)
})

test('optional editor, math, model picker and on-request cards stay out of first paint', () => {
  for (const name of ['codemirror', 'MarkdownComposer', 'katex', 'ChatSettingsPanel', 'SideQuestionCard', 'SharedFolderUploadPrompt', 'hostRuntime']) assert.ok(DEFERRED_CHUNK_NAMES.includes(name), name)
})

test('the image viewer and the drawer apps pane and sheets stay out of first paint', () => {
  for (const name of ['ImageLightboxViewer', 'AppsDirectory', 'InstallSheet', 'ShareAppSheet']) {
    assert.ok(DEFERRED_CHUNK_NAMES.includes(name), name)
  }
})

const SHELL_DIALOGS = ['GlobalSearch', 'KeyboardShortcutsDialog', 'NotificationsView']

test('optional shell dialogs stay out of the first paint', () => {
  for (const name of SHELL_DIALOGS) assert.ok(DEFERRED_CHUNK_NAMES.includes(name), name)
})

// Deferring a dialog means its first open can fail to download after the
// workspace loaded. A dismissible LazySurface keeps that failure inside the
// dialog's own notice instead of the app-wide error screen.
test('a deferred shell dialog that fails to download stays inside its own panel', () => {
  const center = readFileSync(
    new URL('../../components/NotificationBell/NotificationCenter.jsx', import.meta.url), 'utf8',
  )
  for (const name of SHELL_DIALOGS) {
    assert.match(center, new RegExp(`const ${name} = lazy\\(\\(\\) => import\\(`), `${name} is lazy`)
    assert.match(center, new RegExp(`<LazySurface label="[\\w-]+" onDismiss=\\{[^}]+\\}>\\s*<${name}\\b`),
      `${name} renders inside a dismissible LazySurface`)
  }
})
