// Watching files cost every mounted test about 300 MB and half its start-up
// time, for a page that loads once.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createPageTestServer } from './pageTestServer.mjs'

test('the server mounted tests load the app from watches no files', async () => {
  const cacheDir = await mkdtemp(join(tmpdir(), 'page-test-server-'))
  const vite = await createPageTestServer(cacheDir)
  try {
    const { code } = await vite.transformRequest('/src/main.jsx')
    assert.match(code, /App\.jsx/)
    assert.deepEqual(vite.watcher.getWatched(), {})
  } finally {
    await vite.close()
    await rm(cacheDir, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
  }
})
