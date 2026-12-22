/** The shell's shared-folder calls wait for one download and keep their order. */
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { withSharedFolderHost } from '../deferredHost.js'

test('a failed download runs nothing and is retried; calls made while it loads run in order', async () => {
  const ran = []
  let loads = 0
  await withSharedFolderHost(() => ran.push('lost'), async () => { loads += 1; throw new Error('offline') })
  assert.deepEqual(ran, [])

  let arrive
  const load = () => { loads += 1; return new Promise(resolve => { arrive = resolve }) }
  const calls = ['start', 'subscribe', 'command'].map(name => withSharedFolderHost(host => { ran.push(host.tag + name) }, load))
  assert.deepEqual(ran, [], 'nothing runs before the code is here')
  arrive({ tag: 'host:' })
  await Promise.all(calls)
  assert.deepEqual(ran, ['host:start', 'host:subscribe', 'host:command'])
  assert.equal(loads, 2, 'one download serves every call')
})
