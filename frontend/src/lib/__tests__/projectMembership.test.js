import test from 'node:test'
import assert from 'node:assert/strict'

import { linkAccessQuestion, memberFileSource, roleAllows } from '../projectMembership.js'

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

test('recovering a project asks about link access in plain words, and dismissing it recovers nothing', () => {
  const both = linkAccessQuestion({ link_members: 2, open_links: 1 })
  assert.match(both.message, /2 people joined by link, and 1 invite link hasn’t been used yet\./)
  assert.deepEqual(both.choices.map(choice => [choice.value, choice.label]), [
    ['end', 'Recover without them'], ['keep', 'Bring them back'],
  ])
  assert.equal(both.cancelLabel, undefined)
  assert.match(linkAccessQuestion({ link_members: 1 }).message, /1 person joined by link\./)
  assert.match(linkAccessQuestion({ open_links: 3 }).message, /3 invite links haven’t been used yet\./)
  assert.doesNotMatch(both.message, /older/)
})

test('an older invitation that may be a link is named, and the answer covers it', () => {
  const beside = linkAccessQuestion({ open_links: 1, unclear_invites: 1 })
  assert.match(beside.message, /1 invite link hasn’t been used yet\. 1 unused older invitation may have been sent to an @handle or be a link/)
  assert.match(beside.message, /the links and older invitations stop working/)
  const alone = linkAccessQuestion({ unclear_invites: 2 })
  assert.equal(alone.title, 'Keep older invitations?')
  assert.match(alone.message, /^2 unused older invitations may .*they stop working/)
  assert.deepEqual(alone.choices.map(choice => [choice.value, choice.label]), [['end', 'Recover without them'], ['keep', 'Keep them']])
})
