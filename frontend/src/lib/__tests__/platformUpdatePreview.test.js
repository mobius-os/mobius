import test from 'node:test'
import assert from 'node:assert/strict'

import {
  retiredLocalCopies,
  shortSha,
  summarizePreview,
} from '../platformUpdatePreview.js'

test('shortSha truncates and tolerates junk', () => {
  assert.equal(shortSha('0123456789abcdef'), '01234567')
  assert.equal(shortSha('abc'), 'abc')
  assert.equal(shortSha(''), '')
  assert.equal(shortSha(null), '')
})

test('summarizePreview totals files/commits and skips binary counts', () => {
  const preview = {
    total_commits: 132,
    commits_truncated: true,
    commits: [{ sha: 'a', subject: 'one' }, { sha: 'b', subject: 'two' }],
    files: [
      { path: 'a.py', status: 'M', insertions: 3, deletions: 1 },
      { path: 'img.png', status: 'A', insertions: null, deletions: null },
      { path: 'b.py', status: 'D', insertions: 0, deletions: 12 },
    ],
    diff: 'diff --git ...',
    diff_truncated: true,
  }
  const s = summarizePreview(preview)
  assert.equal(s.commitCount, 132)
  assert.equal(s.listedCommitCount, 2)
  assert.equal(s.commitsTruncated, true)
  assert.equal(s.fileCount, 3)
  assert.equal(s.insertions, 3)
  assert.equal(s.deletions, 13)
  assert.equal(s.hasDiff, true)
  assert.equal(s.diffTruncated, true)
})

test('summarizePreview is safe on empty/absent fields', () => {
  const s = summarizePreview({})
  assert.deepEqual(s, {
    commitCount: 0,
    listedCommitCount: 0,
    commitsTruncated: false,
    fileCount: 0,
    insertions: 0,
    deletions: 0,
    hasDiff: false,
    diffTruncated: false,
  })
  // Fully undefined input must not throw.
  assert.equal(summarizePreview(undefined).fileCount, 0)
})

test('retiredLocalCopies links each replaced local copy to its merged platform PR', () => {
  const preview = { retired_paths: [
    { path: 'backend/app/a.py', pr: 1895, unit: 'overlay-units', proof: 'merged-contribution' },
    { path: 'frontend/src/b.js', pr: 1901, unit: null, proof: 'pending-pr' },
  ] }
  assert.deepEqual(retiredLocalCopies(preview), [
    { path: 'backend/app/a.py', pr: 1895, url: 'https://github.com/mobius-os/mobius/pull/1895' },
    { path: 'frontend/src/b.js', pr: 1901, url: 'https://github.com/mobius-os/mobius/pull/1901' },
  ])
})

test('retiredLocalCopies is empty for older servers and drops entries it cannot link', () => {
  assert.deepEqual(retiredLocalCopies(null), [])
  assert.deepEqual(retiredLocalCopies({}), [])
  assert.deepEqual(retiredLocalCopies({ retired_paths: [] }), [])
  assert.deepEqual(retiredLocalCopies({ retired_paths: [
    { path: '', pr: 1 }, { path: 'a.py', pr: '12' }, { path: 'b.py', pr: 0 }, null,
  ] }), [])
})
