import test from 'node:test'
import assert from 'node:assert/strict'

import { api, remoteProjectId, remoteProjectInvite, remoteProjectPath } from '../../api/client.js'

test('a remote project is known here by its invitation, never by its id on its host', () => {
  const id = remoteProjectId('invite-1')
  assert.equal(remoteProjectInvite(id), 'invite-1')
  // A project of this Möbius, even one whose id equals the host's, is local.
  assert.equal(remoteProjectInvite('host-project'), null)
  assert.equal(remoteProjectInvite('8c0c5a4e-0d3e-4d5c-9a8e-1f2b3c4d5e6f'), null)
  assert.equal(remoteProjectInvite('remote-'), null)
  assert.equal(remoteProjectInvite(null), null)
})

test('a remote project sends its project calls through the forwarding route', () => {
  const id = remoteProjectId('invite-1')
  assert.equal(remoteProjectPath(`/projects/${id}`), '/remote-projects/invite-1')
  assert.equal(remoteProjectPath(`/projects/${encodeURIComponent(id)}/file?path=a.txt`), '/remote-projects/invite-1/file?path=a.txt')
  assert.equal(remoteProjectPath(`/projects/${id}/guest-chats`), '/remote-projects/invite-1/guest-chats')
  // Other projects and other routes are untouched.
  assert.equal(remoteProjectPath('/projects/local-project/files'), '/projects/local-project/files')
  assert.equal(remoteProjectPath('/projects'), '/projects')
  assert.equal(remoteProjectPath('/chats'), '/chats')
})

test('the API client sends a remote project request to this Möbius’s forwarding route', async (t) => {
  const originalFetch = globalThis.fetch
  const seen = []
  t.after(() => { globalThis.fetch = originalFetch })
  globalThis.fetch = async url => { seen.push(String(url)); return new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } }) }
  await api.projects.detail(remoteProjectId('invite-1'))
  await api.projects.detail('local-project')
  assert.equal(seen.length, 2)
  assert.match(seen[0], /\/api\/remote-projects\/invite-1$/)
  assert.match(seen[1], /\/api\/projects\/local-project$/)
})
