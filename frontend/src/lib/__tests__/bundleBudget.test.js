/** The first-paint budget follows static imports only; lazy chunks stay outside it. */
import { test } from 'node:test'
import assert from 'node:assert/strict'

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

test('the sanitiser for math and code, and phone location tracking, stay out of first paint', () => {
  for (const name of ['purify.es', 'nativeLocation']) assert.ok(DEFERRED_CHUNK_NAMES.includes(name), name)
})

test('the image viewer and the drawer apps pane and sheets stay out of first paint', () => {
  for (const name of ['ImageLightboxViewer', 'AppsDirectory', 'InstallSheet', 'ShareAppSheet']) {
    assert.ok(DEFERRED_CHUNK_NAMES.includes(name), name)
  }
})

test('optional shell dialogs stay out of the first paint', () => {
  for (const name of ['GlobalSearch', 'KeyboardShortcutsDialog', 'NotificationsView']) {
    assert.ok(DEFERRED_CHUNK_NAMES.includes(name), name)
  }
})

test('the key request card, the set card and the edit diff viewer stay out of the first paint', () => {
  for (const name of ['KeyQuestionCard', 'KeyRequest', 'PullSetCard', 'ToolEditPreview', 'DiffView']) {
    assert.ok(DEFERRED_CHUNK_NAMES.includes(name), name)
  }
})

test('the live screen reader stays out of the first paint', () => {
  assert.ok(DEFERRED_CHUNK_NAMES.includes('screenControlPage'))
})

test('the auto-continue switch stays out of the first paint', () => {
  assert.ok(DEFERRED_CHUNK_NAMES.includes('Switch'))
})
