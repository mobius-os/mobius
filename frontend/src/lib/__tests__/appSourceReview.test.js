import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { sourceReviewQuestion } = await vite.ssrLoadModule('/src/components/Projects/ApplyAppSourceButton.jsx')
const { default: ConfirmDialog } = await vite.ssrLoadModule('/src/components/ui/ConfirmDialog.jsx')

after(() => vite.close())

const DIFF = [
  'diff --git a/service.py b/service.py',
  'new file mode 100644',
  'index 0000000..1111111',
  '--- /dev/null',
  '+++ b/service.py',
  '@@ -0,0 +1 @@',
  '+import os',
  '',
].join('\n')

function render(review) {
  return renderToStaticMarkup(React.createElement(ConfirmDialog, { ...sourceReviewQuestion(review), onAnswer: () => {} }))
}

test('a shared project build asks the owner with the changes it would run shown', () => {
  const markup = render({ tree: 'a'.repeat(40), files: ['service.py'], diff: DIFF, diff_truncated: false })
  assert.match(markup, /Build changes from a shared project\?/)
  assert.match(markup, /runs its code with your access/)
  assert.match(markup, /confirm-dialog__details/)
  assert.match(markup, /service\.py/)
  assert.match(markup, /Build these changes/)
  assert.doesNotMatch(markup, /changed files:/)
})

test('changes too long to show whole still name every changed file', () => {
  const markup = render({ tree: 'a'.repeat(40), files: ['mobius.json', 'service.py'], diff: DIFF, diff_truncated: true })
  assert.match(markup, /changed files: mobius\.json, service\.py\./)
})

test('an ordinary confirmation stays a small card without details', () => {
  const markup = renderToStaticMarkup(React.createElement(ConfirmDialog, { title: 'Delete?', onAnswer: () => {} }))
  assert.doesNotMatch(markup, /confirm-dialog--details|confirm-dialog__details/)
})
