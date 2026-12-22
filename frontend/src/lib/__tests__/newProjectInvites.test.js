import test from 'node:test'
import assert from 'node:assert/strict'
import { inviteToNewProject } from '../newProjectInvites.js'

const reply = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })

// Both invite routes refuse unknown fields, as the server does.
function strictApi() {
  const sent = []
  const accepts = (payload, fields) => Object.keys(payload).every(key => fields.includes(key))
  return {
    sent,
    async sendHandleInvite(payload) {
      sent.push(['handle', payload])
      return accepts(payload, ['project_id', 'handle']) ? reply(200, { delivery: 'delivered' }) : reply(422, { detail: 'extra field' })
    },
    async createInvite(projectId, payload) {
      sent.push(['link', projectId, payload])
      return accepts(payload, ['invitee_name']) ? reply(200, { join_url: 'https://example.test/join#x' }) : reply(422, { detail: 'extra field' })
    },
  }
}

test('inviting from the New project window sends only the fields the invite routes accept', async () => {
  const api = strictApi()
  const result = await inviteToNewProject(api, 'p1', { handles: ['ada', 'grace'], wantLink: true })
  assert.deepEqual(result.failed, [])
  assert.deepEqual(result.invited.map(item => item.handle), ['ada', 'grace'])
  assert.equal(result.link, 'https://example.test/join#x')
  assert.deepEqual(api.sent, [
    ['handle', { project_id: 'p1', handle: 'ada' }],
    ['handle', { project_id: 'p1', handle: 'grace' }],
    ['link', 'p1', { invitee_name: null }],
  ])
})

test('a refused invitation is reported by name and the others still go out', async () => {
  const api = strictApi()
  api.sendHandleInvite = async payload => (payload.handle === 'ada' ? reply(404, { detail: 'No such @handle.' }) : reply(202, { delivery: 'unconfirmed' }))
  const result = await inviteToNewProject(api, 'p1', { handles: ['ada', 'grace'] })
  assert.deepEqual(result.invited, [{ handle: 'grace', delivery: 'unconfirmed' }])
  assert.equal(result.failed.length, 1)
  assert.equal(result.failed[0].handle, 'ada')
  assert.match(result.failed[0].message, /No such @handle/)
  assert.equal(result.link, null)
})
