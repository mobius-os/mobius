// The "merge all" card lists every pull request it would merge: one row each,
// with the pull request, its merge method and how much it changes, so the owner
// sees the whole set before the single tap approves them together.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import { RequestBatch } from '../OwnerRequestsPanel.jsx'

const BATCH = [
  { pr: 'acme/widgets#17', title: 'Trim silence', method: 'Squash and merge',
    changes: { files: 3, added: 40, removed: 15 } },
  { pr: 'acme/widgets#21', title: 'Fix the clock', method: 'Merge',
    changes: { files: 1, added: 2, removed: 2 } },
  { pr: 'acme/widgets#22', title: 'Add to the queue', method: 'Add to the merge queue' },
]

const render = batch => renderToStaticMarkup(createElement(RequestBatch, { batch }))

test('the batch card renders one row for each pull request', () => {
  const html = render(BATCH)
  const rows = html.match(/owner-requests__batch-pr/g) || []
  assert.equal(rows.length, 3, 'one row per pull request')
  for (const pr of BATCH) {
    assert.ok(html.includes(pr.pr), `names ${pr.pr}`)
    assert.ok(html.includes(pr.title), `shows the title of ${pr.pr}`)
    assert.ok(html.includes(pr.method), `shows the method of ${pr.pr}`)
  }
  // The per-PR size line is the diff viewers' files/added/removed, only where known.
  assert.ok(/3 files changed/.test(html) && /\+40/.test(html) && /−15/.test(html), 'first PR shows its size')
  assert.ok(/1 file changed/.test(html), 'a single-file PR is singular')
  // The queue PR has no change counts, so no size line is drawn for it.
  assert.equal((html.match(/files? changed/g) || []).length, 2, 'only PRs with known counts show a size')
})

test('an empty or missing batch renders nothing', () => {
  assert.equal(render([]), '')
  assert.equal(renderToStaticMarkup(createElement(RequestBatch, {})), '')
})
