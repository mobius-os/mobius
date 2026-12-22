/* The standing approval in Settings: allow one organization, turn it off, and read what was done under it. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { setTimeout as tick } from 'node:timers/promises'
import GithubStandingGrant from '../../components/SettingsView/GithubStandingGrant.jsx'
import { describeUse, organizationName, standingGrantsApi } from '../githubStandingGrants.js'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'

const json = (body, status = 200) => new Response(JSON.stringify(body), { status })

function findNode(node, matches) {
  if (Array.isArray(node)) return node.map(child => findNode(child, matches)).find(Boolean)
  if (!node || typeof node !== 'object') return null
  if (matches(node)) return node
  return findNode(node.props?.children, matches)
}

const findButton = (node, label) => findNode(node, child => child.type === 'button' && child.props?.children === label)
const findInput = node => findNode(node, child => child.type === 'input')

test('an organization name is a GitHub name, lowercased', () => {
  assert.equal(organizationName(' Mobius-OS '), 'mobius-os')
  assert.equal(organizationName('@octo'), 'octo')
  assert.equal(organizationName('not a name'), '')
  assert.equal(organizationName('-leading'), '')
})

test('each action under the grant reads as what happened to which version', () => {
  const use = { action: 'merge', repo: 'acme/widgets', number: 7, head_sha: 'a'.repeat(40) }
  assert.equal(describeUse({ ...use, state: 'done', detail: 'merged' }), 'Merged acme/widgets#7 at aaaaaaa')
  assert.equal(describeUse({ ...use, state: 'done', detail: 'queued' }), 'Queued to merge acme/widgets#7 at aaaaaaa')
  assert.equal(describeUse({ ...use, state: 'unconfirmed' }), 'Merge of acme/widgets#7 at aaaaaaa (not confirmed, check GitHub)')
  assert.equal(describeUse({ ...use, action: 'repair-push', state: 'refused' }),
    'Repair push to acme/widgets#7 at aaaaaaa (refused, nothing sent)')
})

test('the owner allows an organization, sees it with its account, and turns it off', async t => {
  const original = { ...standingGrantsApi }
  t.after(() => { Object.assign(standingGrantsApi, original) })
  let grants = []
  const calls = []
  Object.assign(standingGrantsApi, {
    list: async () => json({ grants, uses: [] }),
    allow: async name => {
      calls.push(['allow', name])
      grants = [{ id: 'g1', repo_owner: name, account: 'owner-login' }]
      return json(grants[0])
    },
    revoke: async id => { calls.push(['revoke', id]); grants = []; return json({ revoked: id }) },
  })
  const view = renderHook(() => GithubStandingGrant({}))
  t.after(() => view.unmount())
  await tick(20)
  assert.equal(findButton(view.result.current, 'Allow').props.disabled, true)
  findInput(view.result.current).props.onChange({ target: { value: 'Mobius-OS' } })
  view.rerender()
  await findButton(view.result.current, 'Allow').props.onClick()
  view.rerender()
  assert.deepEqual(calls, [['allow', 'mobius-os']])
  assert.match(JSON.stringify(view.result.current), /mobius-os.*as.*owner-login/)
  await findButton(view.result.current, 'Turn off').props.onClick()
  view.rerender()
  assert.deepEqual(calls.at(-1), ['revoke', 'g1'])
  assert.ok(!findButton(view.result.current, 'Turn off'))
})

test('a refusal is shown in the server words', async t => {
  const original = { ...standingGrantsApi }
  t.after(() => { Object.assign(standingGrantsApi, original) })
  Object.assign(standingGrantsApi, {
    list: async () => json({ grants: [], uses: [] }),
    allow: async () => json({ detail: 'Connect GitHub in Settings first.' }, 409),
  })
  const view = renderHook(() => GithubStandingGrant({}))
  t.after(() => view.unmount())
  await tick(20)
  findInput(view.result.current).props.onChange({ target: { value: 'acme' } })
  view.rerender()
  await findButton(view.result.current, 'Allow').props.onClick()
  view.rerender()
  assert.match(JSON.stringify(view.result.current), /Connect GitHub in Settings first\./)
})

test('while GitHub is disconnected a standing grant can still be turned off, not allowed', async t => {
  const original = { ...standingGrantsApi }
  t.after(() => { Object.assign(standingGrantsApi, original) })
  Object.assign(standingGrantsApi, { list: async () => json({ grants: [{ id: 'g1', repo_owner: 'acme', account: 'old' }], uses: [] }) })
  const view = renderHook(() => GithubStandingGrant({ connected: false }))
  t.after(() => view.unmount())
  await tick(20)
  assert.ok(findButton(view.result.current, 'Turn off'))
  assert.ok(!findButton(view.result.current, 'Allow'))
})
