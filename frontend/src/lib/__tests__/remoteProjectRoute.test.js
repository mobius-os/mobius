import test from 'node:test'
import assert from 'node:assert/strict'

import { api, remoteProjectPath, routeRemoteProject } from '../../api/client.js'

test('an open remote project sends its project calls through the forwarding route', () => {
  const release = routeRemoteProject('host-project', 'invite-1')
  try {
    assert.equal(remoteProjectPath('/projects/host-project'), '/remote-projects/invite-1')
    assert.equal(remoteProjectPath('/projects/host-project/file?path=a.txt'), '/remote-projects/invite-1/file?path=a.txt')
    assert.equal(remoteProjectPath('/projects/host-project/artifacts'), '/remote-projects/invite-1/artifacts')
    // Other projects and other routes are untouched.
    assert.equal(remoteProjectPath('/projects/local-project/files'), '/projects/local-project/files')
    assert.equal(remoteProjectPath('/projects'), '/projects')
    assert.equal(remoteProjectPath('/chats'), '/chats')
  } finally {
    release()
  }
  assert.equal(remoteProjectPath('/projects/host-project'), '/projects/host-project')
})

test('releasing an older route keeps a newer one for the same project', () => {
  const first = routeRemoteProject('host-project', 'invite-1')
  const second = routeRemoteProject('host-project', 'invite-2')
  first()
  assert.equal(remoteProjectPath('/projects/host-project'), '/remote-projects/invite-2')
  second()
  assert.equal(remoteProjectPath('/projects/host-project'), '/projects/host-project')
})

test('the API client sends a routed project request to this Möbius’s forwarding route', async (t) => {
  const originalFetch = globalThis.fetch
  const seen = []
  t.after(() => { globalThis.fetch = originalFetch })
  globalThis.fetch = async url => { seen.push(String(url)); return new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } }) }
  const release = routeRemoteProject('host-project', 'invite-1')
  try {
    await api.projects.detail('host-project')
  } finally {
    release()
  }
  assert.equal(seen.length, 1)
  assert.match(seen[0], /\/api\/remote-projects\/invite-1$/)
})
