import test from 'node:test'
import assert from 'node:assert/strict'
import { reportBootFailure } from '../bootFailure.js'

const FAILURE = JSON.stringify({
  reason: 'modules did not load',
  at: '2026-12-28T19:28:03.000Z',
  afterMs: 120,
  online: true,
  retried: true,
  files: [{ file: 'index-abc.js', state: '404' }],
})

function browser(t, entries) {
  const values = new Map(Object.entries(entries))
  const store = {
    getItem: key => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: key => values.delete(key),
  }
  const posts = []
  const saved = ['localStorage', 'sessionStorage', 'fetch', 'location']
    .map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)])
  const define = (name, value) => Object.defineProperty(globalThis, name, { value, configurable: true, writable: true })
  define('localStorage', store)
  define('sessionStorage', { getItem: () => null, setItem() {} })
  define('location', { pathname: '/shell/', href: 'https://mobius.test/shell/' })
  define('fetch', async (url, options) => { posts.push({ url, body: JSON.parse(options.body) }) })
  t.mock.method(console, 'error', () => {})
  t.after(() => {
    for (const [name, descriptor] of saved) {
      if (descriptor) Object.defineProperty(globalThis, name, descriptor)
      else delete globalThis[name]
    }
  })
  return { store, posts }
}

test('the next working launch reports a kept startup failure exactly once', (t) => {
  const { posts } = browser(t, { token: 'owner', 'mobius:boot-failure': FAILURE })
  reportBootFailure()
  reportBootFailure()
  assert.equal(posts.length, 1)
  assert.equal(posts[0].url, '/api/client-error')
  assert.equal(posts[0].body.where, 'boot')
  assert.match(posts[0].body.message, /2026-12-28T19:28:03.*modules did not load.*index-abc\.js \(404\)/)
})

test('a signed-out launch keeps the failure until someone can report it', (t) => {
  const { store, posts } = browser(t, { 'mobius:boot-failure': FAILURE })
  reportBootFailure()
  assert.equal(posts.length, 0)
  assert.equal(store.getItem('mobius:boot-failure'), FAILURE)
})

test('an unreadable record is dropped without disturbing the launch', (t) => {
  const { store, posts } = browser(t, { token: 'owner', 'mobius:boot-failure': '{' })
  reportBootFailure()
  assert.equal(posts.length, 0)
  assert.equal(store.getItem('mobius:boot-failure'), null)
})
