import test from 'node:test'
import assert from 'node:assert/strict'
import { QueryClient, QueryObserver } from '@tanstack/query-core'

import { invalidateEventFedCachesAfterReconnect } from '../eventFedCaches.js'

const KEY = ['auth', 'providers', 'status']

for (const queryKey of [
  ['theme'], ['models', 'registry'], KEY, ['settings'], ['app-source', '1'],
  ['chat-app-artifacts', 'chat'], ['chat-activity', 'chat'], ['notifications', 'approvals'],
  ['projects', 'files', 'project'], ['projects', 'git', 'project'],
  ['platform', 'auto-update'],
]) {
  test(`reconnect refetches missed updates for ${queryKey.join('/')}`, async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
    let serverValue = 'before disconnect'
    let reads = 0
    const observer = new QueryObserver(client, {
      queryKey,
      queryFn: async () => { reads += 1; return serverValue },
      staleTime: Infinity,
    })
    const unsubscribe = observer.subscribe(() => {})
    try {
      await observer.refetch()
      assert.equal(client.getQueryData(queryKey), serverValue)
      serverValue = 'changed while disconnected'
      await Promise.all(invalidateEventFedCachesAfterReconnect(client))
      assert.equal(client.getQueryData(queryKey), serverValue)
      assert.equal(reads, 2)
    } finally {
      unsubscribe()
      client.clear()
    }
  })
}

test('reconnect replaces a first automatic update read that is still out', async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } })
  const answers = []
  const observer = new QueryObserver(client, {
    queryKey: ['platform', 'auto-update'],
    queryFn: () => new Promise(resolve => answers.push(resolve)),
  })
  const unsubscribe = observer.subscribe(() => {})
  try {
    const refreshed = Promise.all(invalidateEventFedCachesAfterReconnect(client))
    for (let turn = 0; turn < 20 && answers.length < 2; turn += 1) {
      await new Promise(resolve => setImmediate(resolve))
    }
    assert.equal(answers.length, 2, 'the read still out was joined, not replaced')
    answers[1]('after the change')
    answers[0]('before the change')
    await refreshed
    assert.equal(client.getQueryData(['platform', 'auto-update']), 'after the change')
  } finally {
    unsubscribe()
    client.clear()
  }
})
