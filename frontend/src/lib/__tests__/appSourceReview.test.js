import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { sourceReviewQuestion, unseenSourceChanges } = await vite.ssrLoadModule('/src/components/Projects/ApplyAppSourceButton.jsx')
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

const BINARY = [
  'diff --git a/helper.so b/helper.so',
  'new file mode 100644',
  'index 0000000..2222222',
  'Binary files /dev/null and b/helper.so differ',
  '',
].join('\n')

test('a shared project build asks the owner with the changes it would run shown', () => {
  const review = { tree: 'a'.repeat(40), files: ['service.py'], diff: DIFF, diff_truncated: false }
  const question = sourceReviewQuestion(review)
  assert.deepEqual(unseenSourceChanges(review), [])
  assert.equal(question.tone, undefined)
  const markup = render(review)
  assert.match(markup, /Build changes made in a shared project\?/)
  assert.match(markup, /runs its code with your access/)
  assert.match(markup, /confirm-dialog__details/)
  assert.match(markup, /service\.py/)
  assert.match(markup, /Build these changes/)
  assert.doesNotMatch(markup, /can’t be shown/)
})

test('changes the dialog cannot show are named, listed and confirmed only as a warning', () => {
  // The cut lands in service.py; the binary file and z.py are not shown.
  const review = {
    tree: 'a'.repeat(40), files: ['helper.so', 'service.py', 'z.py'],
    diff: BINARY + DIFF, diff_truncated: true,
  }
  assert.deepEqual(unseenSourceChanges(review), ['helper.so', 'service.py', 'z.py'])
  const question = sourceReviewQuestion(review)
  assert.equal(question.tone, 'danger')
  assert.equal(question.confirmLabel, 'Build anyway')
  const markup = render(review)
  assert.match(markup, /can’t be shown here \(helper\.so, service\.py, z\.py\)/)
  // A file past the cut still has its own row.
  assert.match(markup, /title="z\.py"/)
})

test('a long list of unseen files is shortened in the message', () => {
  const files = ['a.bin', 'b.bin', 'c.bin', 'd.bin', 'e.bin']
  const question = sourceReviewQuestion({ tree: 'a'.repeat(40), files, diff: '', diff_truncated: true })
  assert.match(question.message, /\(a\.bin, b\.bin, c\.bin and 2 more\)/)
})

test('an ordinary confirmation stays a small card without details', () => {
  const markup = renderToStaticMarkup(React.createElement(ConfirmDialog, { title: 'Delete?', onAnswer: () => {} }))
  assert.doesNotMatch(markup, /confirm-dialog--details|confirm-dialog__details/)
})
