import { after, before, test } from 'node:test'
import assert from 'node:assert/strict'

import {
  beginEphemeralAuth,
  clearEphemeralAuthSession,
  setEphemeralAuthSession,
} from '../../api/client.js'
import {
  clearMediaTokenCache,
  followFreshMediaLink,
  mediaTokenParam,
} from '../../api/mediaToken.js'

const previousFetch = globalThis.fetch

before(() => {
  beginEphemeralAuth()
})

after(() => {
  clearEphemeralAuthSession()
  clearMediaTokenCache()
  globalThis.fetch = previousFetch
})

test('embedded media cache rotates with the ephemeral chat session', async () => {
  clearMediaTokenCache()
  let mintCount = 0
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    async json() { return { token: `media-${++mintCount}` } },
  })

  setEphemeralAuthSession('session-old', 'instance-1')
  assert.equal(await mediaTokenParam('chat-1'), '?token=media-1')
  assert.equal(await mediaTokenParam('chat-1'), '?token=media-1')
  assert.equal(mintCount, 1, 'same embedded session should reuse its media token')

  setEphemeralAuthSession('session-new', 'instance-1')
  assert.equal(await mediaTokenParam('chat-1'), '?token=media-2')
  assert.equal(mintCount, 2, 'successful session replacement must mint new media authority')

  clearEphemeralAuthSession()
  assert.equal(await mediaTokenParam('chat-1'), '?token=media-3')
  assert.equal(mintCount, 3, 'clearing the session must invalidate its cached media token')
})

test('expired media tokens are removed and minted again', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-expiry', 'instance-1')
  let mintCount = 0
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    async json() { return { token: `media-${++mintCount}` } },
  })
  const originalNow = Date.now
  let now = 1_000_000
  Date.now = () => now
  try {
    assert.equal(await mediaTokenParam('chat-expiry'), '?token=media-1')
    now += 10 * 60 * 1000
    assert.equal(await mediaTokenParam('chat-expiry'), '?token=media-2')
    assert.equal(mintCount, 2)
  } finally {
    Date.now = originalNow
  }
})

test('current media tokens remain reusable across a large working set', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-churn', 'instance-1')
  let mintCount = 0
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    async json() { return { token: `media-${++mintCount}` } },
  })

  const chatCount = 64
  for (let index = 0; index < chatCount; index += 1) {
    await mediaTokenParam(`chat-${index}`)
  }
  await mediaTokenParam('chat-0')

  assert.equal(
    mintCount,
    chatCount,
    'a still-current token should not be evicted because other chats were used',
  )
})

test('callers asking at once share one token request', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-shared', 'instance-1')
  let mintCount = 0
  let release
  const gate = new Promise(resolve => { release = resolve })
  globalThis.fetch = async () => {
    mintCount += 1
    await gate
    return { ok: true, status: 200, async json() { return { token: `media-${mintCount}` } } }
  }
  const pressed = mediaTokenParam('chat-shared')
  const clicked = mediaTokenParam('chat-shared')
  release()
  assert.deepEqual(await Promise.all([pressed, clicked]), ['?token=media-1', '?token=media-1'])
  assert.equal(mintCount, 1)
})

test('a request from a replaced session is not shared with the new one', async () => {
  clearMediaTokenCache()
  let mintCount = 0
  globalThis.fetch = async () => ({
    ok: true, status: 200, async json() { return { token: `media-${++mintCount}` } },
  })
  setEphemeralAuthSession('session-before', 'instance-1')
  const before = mediaTokenParam('chat-rotate')
  setEphemeralAuthSession('session-after', 'instance-1')
  const after = mediaTokenParam('chat-rotate')
  assert.deepEqual(await Promise.all([before, after]), ['?token=media-1', '?token=media-2'])
})

async function withGlobals(overrides, fn) {
  const previous = Object.fromEntries(Object.keys(overrides).map(key => [key, globalThis[key]]))
  Object.assign(globalThis, overrides)
  try {
    return await fn()
  } finally {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete globalThis[key]
      else globalThis[key] = value
    }
  }
}

async function withoutUnhandledRejections(fn) {
  const rejections = []
  const record = reason => rejections.push(reason)
  process.on('unhandledRejection', record)
  try {
    await fn()
    await new Promise(resolve => setTimeout(resolve, 0))
  } finally {
    process.off('unhandledRejection', record)
  }
  assert.deepEqual(rejections, [])
}

async function withClock(start, fn) {
  const originalNow = Date.now
  const clock = { now: start }
  Date.now = () => clock.now
  try {
    return await fn(clock)
  } finally {
    Date.now = originalNow
  }
}

function mintTokens(prefix) {
  let count = 0
  globalThis.fetch = async () => ({
    ok: true,
    status: 200,
    async json() { return { token: `${prefix}-${++count}` } },
  })
}

/** A plain left click on a link rendered with the given href. */
function linkClick(href) {
  const event = { button: 0, prevented: false, currentTarget: { href } }
  event.preventDefault = () => { event.prevented = true }
  return event
}

const hrefFor = name => param => `/api/chats/chat/uploads/${name}${param}`

function noTabs() {
  return { open() { throw new Error('the browser follows the link; no tab may be opened') } }
}

test('a click with a fresh cached token refreshes the link and lets the browser follow it', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-follow', 'instance-1')
  mintTokens('media')
  await withClock(5_000_000, async clock => {
    // The link renders with the first token; the cache hands out a newer one
    // later, and the click must carry that one rather than the rendered token.
    const rendered = await mediaTokenParam('chat')
    clock.now += 11 * 60 * 1000
    await mediaTokenParam('chat')
    const event = linkClick(hrefFor('a.pdf')(rendered))
    const outcome = await withGlobals({ window: noTabs() },
      () => followFreshMediaLink(event, 'chat', hrefFor('a.pdf')))
    assert.equal(outcome, 'followed')
    assert.equal(event.prevented, false, 'the browser opens the link itself, as on an installed iPhone app')
    assert.equal(event.currentTarget.href, '/api/chats/chat/uploads/a.pdf?token=media-2')
  })
})

test('a link clicked after its token expired opens with one minted at click time', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-click', 'instance-1')
  mintTokens('media')
  const opened = []
  const tab = { closed: false, opener: 'shell', location: { replace(url) { tab.url = url } } }
  await withClock(5_000_000, async clock => {
    const rendered = await mediaTokenParam('chat')
    clock.now += 16 * 60 * 1000
    const event = linkClick(hrefFor('a.pdf')(rendered))
    await withGlobals({ window: { open: (...args) => { opened.push(args); return tab } } }, async () => {
      const pending = followFreshMediaLink(event, 'chat', hrefFor('a.pdf'))
      assert.equal(event.prevented, true)
      assert.deepEqual(opened, [['', '_blank']], 'the tab opens inside the click so popup blockers allow it')
      assert.equal(await pending, 'opened')
    })
    assert.equal(tab.url, '/api/chats/chat/uploads/a.pdf?token=media-2')
    assert.equal(tab.opener, null)
    assert.equal(event.currentTarget.href, tab.url)
  })
})

test('when no tab can be reserved the link itself is refreshed for the next tap', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-notab', 'instance-1')
  mintTokens('media')
  const event = linkClick('/api/chats/chat/uploads/a.pdf?token=expired')
  const outcome = await withGlobals({ window: { open: () => null } },
    () => followFreshMediaLink(event, 'chat', hrefFor('a.pdf')))
  assert.equal(outcome, 'refreshed')
  assert.equal(event.prevented, true, 'the expired link must not be followed')
  assert.equal(event.currentTarget.href, '/api/chats/chat/uploads/a.pdf?token=media-1')
})

for (const [label, failingFetch] of [
  ['rejects', async () => { throw new Error('offline') }],
  ['is refused', async () => ({ ok: false, status: 503, async json() { return {} } })],
]) {
  test(`a token request that ${label} closes the reserved tab and reports failure`, async () => {
    clearMediaTokenCache()
    setEphemeralAuthSession(`session-fail-${label}`, 'instance-1')
    globalThis.fetch = failingFetch
    const tab = { closed: false, location: { replace() { throw new Error('must not navigate') } }, close() { tab.closed = true } }
    const event = linkClick('/api/chats/chat/uploads/a.pdf?token=expired')
    await withoutUnhandledRejections(async () => {
      const outcome = await withGlobals({ window: { open: () => tab } },
        () => followFreshMediaLink(event, 'chat', hrefFor('a.pdf')))
      assert.equal(outcome, 'failed')
    })
    assert.equal(tab.closed, true, 'no blank tab is left behind')
  })

  test(`a download whose token request ${label} reports failure without saving`, async () => {
    clearMediaTokenCache()
    setEphemeralAuthSession(`session-dlfail-${label}`, 'instance-1')
    globalThis.fetch = failingFetch
    const document = { createElement() { throw new Error('nothing may be saved') } }
    await withoutUnhandledRejections(async () => {
      const outcome = await withGlobals({ document, window: noTabs() },
        () => followFreshMediaLink(linkClick(''), 'chat', hrefFor('r.zip'), { download: 'r.zip' }))
      assert.equal(outcome, 'failed')
    })
  })
}

test('a tab the owner closed while the token was minting is left alone', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-closed', 'instance-1')
  mintTokens('media')
  const tab = {
    closed: false,
    location: { replace() { throw new Error('a closed tab must not be navigated') } },
    close() { throw new Error('a closed tab must not be closed again') },
  }
  const outcome = await withGlobals({ window: { open: () => tab } }, async () => {
    const pending = followFreshMediaLink(linkClick(''), 'chat', hrefFor('a.pdf'))
    tab.closed = true
    return pending
  })
  assert.equal(outcome, 'cancelled')
})

test('a reserved tab that cannot be navigated is closed, not left blank', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-stuck', 'instance-1')
  mintTokens('media')
  const tab = {
    closed: false,
    location: { replace() { throw new Error('navigation blocked') } },
    close() { tab.closed = true },
  }
  const outcome = await withGlobals({ window: { open: () => tab } },
    () => followFreshMediaLink(linkClick(''), 'chat', hrefFor('a.pdf')))
  assert.equal(outcome, 'failed')
  assert.equal(tab.closed, true)
})

test('a download without a fresh cached token is saved with one minted at click time', async () => {
  clearMediaTokenCache()
  setEphemeralAuthSession('session-download', 'instance-1')
  mintTokens('media')
  const created = []
  const document = {
    createElement() {
      const element = { style: {}, click() { element.clicked = true }, remove() { element.removed = true } }
      created.push(element)
      return element
    },
    body: { append(element) { element.attached = true } },
  }
  const event = linkClick('/api/chats/chat/uploads/r.zip?token=expired')
  const outcome = await withGlobals({ document, window: noTabs() },
    () => followFreshMediaLink(event, 'chat', hrefFor('r.zip'), { download: 'r.zip' }))
  assert.equal(outcome, 'opened')
  assert.equal(event.prevented, true)
  assert.equal(created.length, 1)
  assert.equal(created[0].href, '/api/chats/chat/uploads/r.zip?token=media-1')
  assert.equal(created[0].download, 'r.zip')
  assert.deepEqual([created[0].attached, created[0].clicked, created[0].removed], [true, true, true])
})
