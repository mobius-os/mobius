/* A large update's file list loads a left-out file's own diff when it opens.
   A load still in flight when the list moves on (new rows, or a new loader
   for another review) must not settle into the new list. */
import test, { afterEach } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { click, h, mount, unmountAll } from '../../ChatView/__tests__/mountedRender.js'

const { default: FileDiffList } = await import('../FileDiffList.jsx')
const { parseUnifiedDiff } = await import('../parseUnifiedDiff.js')

afterEach(unmountAll)

const COMBINED = [
  'diff --git a/src/a.js b/src/a.js',
  '--- a/src/a.js',
  '+++ b/src/a.js',
  '@@ -1 +1 @@',
  '-a old',
  '+a new',
  '',
].join('\n')
const files = parseUnifiedDiff(COMBINED)
const summary = [
  { path: 'src/a.js', status: 'M', insertions: 1, deletions: 1 },
  { path: 'src/b.js', status: 'M', insertions: 1, deletions: 1 },
]
const ownDiff = line => ({
  truncated: false,
  diff: ['diff --git a/src/b.js b/src/b.js', '--- a/src/b.js', '+++ b/src/b.js', '@@ -1 +1 @@', '-b old', `+${line}`, ''].join('\n'),
})

function deferred() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

const list = loadFileDiff => h(FileDiffList, { files, summaryOverrides: summary, diffTruncated: true, loadFileDiff })
const rowFor = (container, path) => container.querySelectorAll('button')
  .find(button => button.textContent.includes(path.split('/').pop()))

test('opening a left-out file shows its own diff once loaded', async () => {
  const pending = deferred()
  const view = mount(list(() => pending.promise))
  click(rowFor(view.container, 'src/b.js'))
  assert.match(view.container.textContent, /Loading this file’s changes/)
  await act(async () => { pending.resolve(ownDiff('b from this review')) })
  assert.match(view.container.textContent, /b from this review/)
})

test('a load from an earlier review never settles into the next one', async () => {
  const earlier = deferred()
  const view = mount(list(() => earlier.promise))
  click(rowFor(view.container, 'src/b.js'))

  // The review moves on (its revisions changed) while the old read is in flight.
  view.rerender(list(() => new Promise(() => {})))
  await act(async () => { earlier.resolve(ownDiff('b from the earlier review')) })

  assert.doesNotMatch(view.container.textContent, /b from the earlier review/)
})
