/* The Listen control as a chat draws it: whether it is offered, when it counts
   as on screen, and when setup moves the reader. */
import { after, afterEach, beforeEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { act } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { click, h, mount, unmountAll } from './mountedRender.js'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'

Object.assign(window, { location: { origin: 'http://localhost', href: 'http://localhost/shell/' } })
globalThis.location = window.location
const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: SpokenReply } = await vite.ssrLoadModule('/src/components/ChatView/spokenReply/SpokenReply.jsx')
const { spokenReplyPlayer: player } = await vite.ssrLoadModule('/src/components/ChatView/spokenReply/spokenReplyPlayer.js')
const { SpokenReplyContext } = await vite.ssrLoadModule('/src/components/ChatView/spokenReply/spokenReplyContext.js')
const { ChatSurfaceHiddenContext } = await vite.ssrLoadModule('/src/components/ChatView/chatSurfaceHiddenContext.js')
const { appQueries } = await vite.ssrLoadModule('/src/hooks/queries.js')

const DOCUMENT = { version: 1, locale: 'en', segments: [{ text: 'Hello.' }] }
const KEY = JSON.stringify(DOCUMENT)
const VOICE = { id: 'alba', name: 'Alba', language: 'English', totalBytes: 100, cachedBytes: 0 }
const SETUP = { key: KEY, phase: 'setup', offers: [VOICE], fallback: null, picked: '', error: '' }
const APPS = [
  { id: 7, slug: 'voice', name: 'Voice' },
  { id: 9, slug: 'app-store', name: 'App Store' },
]

let state, client, revealed, attached, stops
const publish = (next, notify = true) => { state = next; if (notify) act(() => listeners.forEach(listener => listener())) }
const listeners = new Set()
beforeEach(t => {
  state = { key: '', phase: 'idle' }
  revealed = 0
  attached = 0
  stops = 0
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  t.mock.method(globalThis, 'fetch', () => new Promise(() => {}))
  t.mock.method(player, 'snapshot', () => state)
  t.mock.method(player, 'subscribe', listener => { listeners.add(listener); return () => listeners.delete(listener) })
  t.mock.method(player, 'attach', () => { attached++; return () => { attached-- } })
  t.mock.method(player, 'stop', () => { stops++ })
  t.mock.method(player, 'listen', () => { publish({ key: KEY, phase: 'checking' }, false) })
})
afterEach(() => { unmountAll(); client.clear() })

const chat = ({ hidden = false, embedded = false } = {}) => h(QueryClientProvider, { client },
  h(ChatSurfaceHiddenContext.Provider, { value: hidden },
    h(SpokenReplyContext.Provider, { value: embedded ? null : reveal }, h(SpokenReply, { document: DOCUMENT }))))
const reveal = () => { revealed++ }
const listenButton = view => view.container.querySelector('.spoken-reply__main')

test('a chat kept mounted behind another view does not count as on screen', () => {
  const view = mount(chat())
  assert.equal(attached, 1)
  view.rerender(chat({ hidden: true }))
  assert.equal(attached, 0)
  view.rerender(chat())
  assert.equal(attached, 1)
})

test('an embedded chat, which cannot speak, offers no control', () => {
  assert.equal(mount(chat({ embedded: true })).container.textContent, '')
})

test('setup comes into view once, at full height, and only for the tap that opened it', () => {
  const view = mount(chat())
  click(listenButton(view))
  publish(SETUP)
  assert.equal(revealed, 0, 'still a small box while the installed apps load')
  act(() => client.setQueryData(appQueries.list.key, APPS))
  return new Promise(resolve => setTimeout(resolve)).then(() => {
    act(() => {})
    assert.match(view.container.textContent, /Choose a voice/)
    assert.equal(revealed, 1)
    publish({ key: KEY, phase: 'downloading', voice: VOICE, percent: 4 })
    publish({ ...SETUP, error: 'The download stopped.' })
    assert.equal(revealed, 1, 'a failure the owner did not tap for leaves their place alone')
  })
})

test('setup can always be closed, and finds the App Store under any address', () => {
  state = SETUP
  const view = mount(chat())
  assert.match(view.container.textContent, /Checking for voices/)
  click(view.container.querySelector('button'))
  assert.equal(stops, 1)
  view.unmount()

  client.setQueryData(appQueries.list.key, APPS.slice(1))
  const missing = mount(chat())
  assert.match(missing.container.textContent, /Add Voice to listen/)
  assert.match(missing.container.querySelector('a').getAttribute('href'), /app=9/)
})
