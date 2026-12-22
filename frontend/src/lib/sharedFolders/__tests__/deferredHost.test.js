/** The shell's shared-folder calls wait for one download and keep their order. */
import { test } from 'node:test'
import assert from 'node:assert/strict'

const fresh = name => import(`../deferredHost.js?${name}`)

test('calls made while the host code downloads run once it is here, in order', async () => {
  const { withSharedFolderHost } = await fresh('slow')
  const ran = []
  let loads = 0
  let arrive
  const load = () => { loads += 1; return new Promise(resolve => { arrive = resolve }) }
  const calls = ['start', 'subscribe', 'command'].map(name => withSharedFolderHost(host => { ran.push(host.tag + name) }, load))
  assert.deepEqual(ran, [], 'nothing runs before the code is here')
  arrive({ tag: 'host:' })
  await Promise.all(calls)
  assert.deepEqual(ran, ['host:start', 'host:subscribe', 'host:command'])
  assert.equal(loads, 1, 'one download serves every call')
})

test('after a failed download no later call half-starts the host', async () => {
  const { withSharedFolderHost } = await fresh('failed')
  const ran = []
  await withSharedFolderHost(() => ran.push('start'), async () => null)
  await withSharedFolderHost(() => ran.push('command'), async () => ({}))
  assert.deepEqual(ran, [])
})
