import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  changeTree,
  gitAnnotationForEntry,
  gitChangeCount,
  gitIdentityLabel,
  gitStatusPresentation,
  onlyUntrackedSharedFiles,
  remoteSyncActions,
  remoteSyncPresentation,
} from '../projectGit.js'

const changes = [
  { path: 'README.md', status: 'modified', staged: false },
  { path: 'src/app.js', status: 'added', staged: true },
  { path: 'src/lib/new.js', status: 'untracked', staged: false },
]

test('changed files are listed in their folders, and a chain of single folders is one row', () => {
  const { folders, files } = changeTree(['z.md', 'b/one/two/x.md', 'a/2.md', 'a/1.md', 'a/deep/3.md'].map(path => ({ path })))
  assert.deepEqual(files.map(file => file.path), ['z.md'])
  assert.deepEqual(folders.map(folder => [folder.name, folder.path]), [['a', 'a'], ['b/one/two', 'b/one/two']])
  assert.deepEqual(folders[0].files.map(file => file.path), ['a/1.md', 'a/2.md'])
  assert.deepEqual(folders[0].folders.map(folder => folder.path), ['a/deep'])
})

test('file annotations preserve concise Git status and readable meaning', () => {
  assert.deepEqual(
    gitAnnotationForEntry(changes, { path: 'README.md', type: 'file' }),
    { kind: 'file', count: 1, status: 'modified', staged: false, code: 'M', label: 'Modified' },
  )
  assert.equal(gitStatusPresentation('conflict').code, '!')
  // No staging step: a file Git has never seen reads as Added.
  assert.deepEqual(gitStatusPresentation('untracked'), gitStatusPresentation('added'))
  assert.equal(gitAnnotationForEntry(changes, { path: 'clean.md', type: 'file' }), null)
})

test('folders aggregate all changed descendants without inventing a status', () => {
  assert.deepEqual(
    gitAnnotationForEntry(changes, { path: 'src', type: 'directory' }),
    { kind: 'directory', count: 2, code: '2', label: '2 changed' },
  )
  assert.equal(gitAnnotationForEntry(changes, { path: 'docs', type: 'directory' }), null)
})

test('repository identity and totals are robust to clean and detached states', () => {
  assert.equal(gitChangeCount({ available: true, counts: { modified: 2, untracked: 1 } }), 3)
  assert.equal(gitChangeCount({ available: false, counts: { modified: 2 } }), 0)
  assert.equal(gitIdentityLabel({ available: true, branch: 'main', head: '12345678' }), 'main')
  assert.equal(gitIdentityLabel({ available: true, branch: null, head: '12345678' }), '12345678')
})

test('remote synchronization exposes only safe fast-forward actions', () => {
  const ready = {
    available: true, connected: true, github_connected: true,
    ahead: 2, behind: 0, dirty: false, diverged: false, push_branch: 'main',
  }
  assert.equal(remoteSyncPresentation(ready).title, '2 commits ready to push')
  assert.deepEqual(remoteSyncActions(ready), { fetch: true, pull: false, push: true })
  assert.deepEqual(
    remoteSyncActions({ ...ready, behind: 1, diverged: true }),
    { fetch: true, pull: false, push: false },
  )
  assert.deepEqual(
    remoteSyncActions({ ...ready, ahead: 0, behind: 1 }),
    { fetch: true, pull: true, push: false },
  )
  assert.equal(remoteSyncActions({ ...ready, dirty: true }).push, false)
  assert.equal(remoteSyncActions({ ...ready, github_connected: false }).fetch, false)
})

test('push stays closed when the branch has no reviewed GitHub destination', () => {
  const untracked = {
    available: true, connected: true, github_connected: true,
    ahead: 1, behind: 0, dirty: false, diverged: false, push_branch: null,
  }
  assert.equal(remoteSyncActions(untracked).push, false)
  assert.equal(remoteSyncPresentation(untracked).title, 'No GitHub branch to push to')
})

test('only a complete shared status of untracked files is described as new files', () => {
  const shared = { available: true, repository_scope: 'shared', counts: { untracked: 3 }, truncated: false }
  assert.equal(onlyUntrackedSharedFiles(shared), true)
  assert.equal(onlyUntrackedSharedFiles({ ...shared, counts: { untracked: 1, modified: 1 } }), false)
  assert.equal(onlyUntrackedSharedFiles({ ...shared, counts: { untracked: 1, added: 1 } }), false)
  assert.equal(onlyUntrackedSharedFiles({ ...shared, repository_scope: 'project' }), false)
  assert.equal(onlyUntrackedSharedFiles({ ...shared, truncated: true }), false)
  assert.equal(onlyUntrackedSharedFiles({ ...shared, counts: {} }), false)
  assert.equal(onlyUntrackedSharedFiles({ ...shared, available: false }), false)
})

test('an empty commit preview never points the owner at a missing list', () => {
  const ready = {
    available: true, connected: true, github_connected: true,
    ahead: 1, behind: 0, dirty: false, diverged: false, push_branch: 'main',
  }
  const listed = remoteSyncPresentation({ ...ready, commits: [{ id: 'abc1234', subject: 'Complete' }] })
  assert.equal(listed.copy, 'Review the list below, then publish explicitly.')
  for (const commits of [[], undefined]) {
    const unlisted = remoteSyncPresentation({ ...ready, commits })
    assert.equal(unlisted.title, '1 commit ready to push')
    assert.equal(unlisted.tone, 'warn')
    assert.doesNotMatch(unlisted.copy, /list below/)
    assert.match(unlisted.copy, /Review them locally before publishing/)
  }
})

test('a partial commit preview sends the owner to review unlisted commits locally', () => {
  const ready = {
    available: true, connected: true, github_connected: true,
    ahead: 2, behind: 0, dirty: false, diverged: false, push_branch: 'main',
  }
  const one = [{ id: 'abc1234', subject: 'Newer' }]
  const partial = remoteSyncPresentation({ ...ready, commits: one })
  assert.equal(partial.title, '2 commits ready to push')
  assert.equal(partial.tone, 'warn')
  assert.equal(partial.copy, 'The list below shows 1 of 2. Review the 1 unlisted commit locally before publishing.')
  const capped = remoteSyncPresentation({
    ...ready, ahead: 21,
    commits: Array.from({ length: 20 }, (_, index) => ({ id: `c${index}`, subject: 'Row' })),
  })
  assert.equal(capped.tone, 'warn')
  assert.match(capped.copy, /shows 20 of 21\. Review the 1 unlisted commit locally/)
  const full = remoteSyncPresentation({ ...ready, commits: [...one, { id: 'def5678', subject: 'Older' }] })
  assert.equal(full.tone, 'ready')
  assert.equal(full.copy, 'Review the list below, then publish explicitly.')
})
