import test from 'node:test'
import assert from 'node:assert/strict'

import { memberFileSource, roleAllows } from '../projectMembership.js'

const WRITES = ['writeFile', 'writeBytes', 'createFolder', 'deleteFile', 'move']
const COMMITS = ['initGit', 'commitGit']

test('a member’s files offer only what their role may do on the owner’s Möbius', () => {
  const viewer = memberFileSource('remote-1', 'viewer')
  assert.equal(viewer.readOnly, true)
  for (const name of [...WRITES, ...COMMITS]) assert.equal(viewer[name], undefined, name)
  for (const name of ['files', 'readFile', 'changes', 'gitStatus', 'gitDiff']) assert.equal(typeof viewer[name], 'function', name)

  const editor = memberFileSource('remote-1', 'editor')
  assert.equal(editor.readOnly, false)
  for (const name of WRITES) assert.equal(typeof editor[name], 'function', name)
  for (const name of COMMITS) assert.equal(editor[name], undefined, name)

  const maintainer = memberFileSource('remote-1', 'maintainer')
  for (const name of [...WRITES, ...COMMITS]) assert.equal(typeof maintainer[name], 'function', name)
})

test('an unknown role is treated as the least one', () => {
  assert.equal(roleAllows(undefined, 'editor'), false)
  assert.equal(roleAllows('editor', 'editor'), true)
  assert.equal(roleAllows('maintainer', 'editor'), true)
  assert.equal(memberFileSource('remote-1', 'stranger').readOnly, true)
})

test('a member’s new role is the same file source, so the editor keeps its typing (ProjectFinder resets only for another source)', () => {
  const ids = ['viewer', 'editor', 'maintainer'].map(role => memberFileSource('remote-1', role).id)
  assert.equal(new Set(ids).size, 1)
  assert.notEqual(memberFileSource('remote-2', 'editor').id, ids[0])
})
