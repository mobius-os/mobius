import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  canGetJoinLink, handleFromInput, invitationOutcome, PEOPLE_INTRO, personStateLabel, sheetView,
} from '../chatShareSheet.js'
import {
  forgetGuestPass, forgetJoin, grantRefused, guestJoinProblem, joinMayWorkLater, joinToSend,
  readGuestPass, rememberGuestPass, shareEnded,
} from '../chatGuestPass.js'
import { followPublicChat, publicChatView } from '../publicChatView.js'

test('a typed handle becomes one @handle, and blank typing is nothing to send', () => {
  assert.equal(handleFromInput('  alice '), '@alice')
  assert.equal(handleFromInput('@@alice'), '@alice')
  assert.equal(handleFromInput('  @ '), '')
})

test('the plain words about what sharing gives stay until the first invitation', () => {
  assert.equal(sheetView({ people: [], link: { on: false, url: null } }).showIntro, true)
  assert.equal(sheetView({ people: [{ id: 'm1', handle: '@alice', kind: 'handle', state: 'invited' }] }).showIntro, false)
  for (const words of ['read what is said in this chat', 'not the steps behind them', 'write to your agent', 'your subscription', 'files and connected accounts', 'Approvals, keys and restarts stay yours']) {
    assert.ok(PEOPLE_INTRO.includes(words), words)
  }
})

test('a refused chat shows its refusal instead of controls', () => {
  const view = sheetView({ refusal: 'A project’s chat is shared with its project.', people: [] })
  assert.equal(view.refusal, 'A project’s chat is shared with its project.')
})

test('the public link is shown only while it is on', () => {
  assert.equal(sheetView({ link: { on: true, url: 'https://m.example/view-chat#t' } }).linkUrl, 'https://m.example/view-chat#t')
  assert.equal(sheetView({ link: { on: false, url: 'https://m.example/view-chat#old' } }).linkUrl, '')
  assert.equal(sheetView(undefined).linkOn, false)
})

test('a join link is offered only when their Möbius could not take the invitation', () => {
  const failed = invitationOutcome({ delivery: 'failed', join_url: 'https://m.example/join-chat#s' }, '@bob')
  assert.equal(failed.joinUrl, 'https://m.example/join-chat#s')
  assert.equal(failed.tone, 'warning')
  assert.equal(invitationOutcome({ delivery: 'delivered', join_url: 'https://x' }, '@bob').joinUrl, '')
  assert.equal(invitationOutcome({ delivery: 'unconfirmed' }, '@bob').joinUrl, '')
  assert.match(invitationOutcome({ delivery: 'delivered' }, '@bob').text, /sent to @bob/)
})

test('a person reads as invited until they join', () => {
  assert.equal(personStateLabel({ state: 'invited' }), 'Invited')
  assert.equal(personStateLabel({ state: 'joined' }), 'Joined')
  assert.equal(personStateLabel({ state: 'joined', kind: 'link' }), 'Joined by link')
  assert.equal(personStateLabel({ state: 'left', kind: 'link' }), 'Left')
  assert.equal(personStateLabel({ state: 'ended', kind: 'link' }), 'Access ended')
})

test('a join link is made for anyone not in yet, and again for someone who joined by one', () => {
  assert.equal(canGetJoinLink({ state: 'invited', kind: 'handle' }), true)
  assert.equal(canGetJoinLink({ state: 'joined', kind: 'link' }), true)
  assert.equal(canGetJoinLink({ state: 'joined', kind: 'handle' }), false)
  assert.equal(canGetJoinLink({ state: 'ended', kind: 'handle' }), true)
  assert.equal(canGetJoinLink({ state: 'left', kind: 'link' }), false)
})

function tabStorage() {
  const store = new Map()
  return { store, getItem: key => store.get(key) ?? null, setItem: (key, value) => store.set(key, value), removeItem: key => store.delete(key) }
}

test('a join is sent with one key until it is settled, also after a reload', () => {
  const storage = tabStorage()
  assert.equal(joinToSend('', storage), null)
  const first = joinToSend('secret-1', storage)
  assert.equal(first.secret, 'secret-1')
  assert.match(first.key, /^[0-9a-f]{32}$/)
  // A reload has no secret in its address any more; opening the link again has.
  assert.deepEqual(joinToSend('', storage), first)
  assert.deepEqual(joinToSend('secret-1', storage), first)
  assert.notEqual(joinToSend('secret-2', storage).key, first.key)
  forgetJoin(storage)
  assert.equal(joinToSend('', storage), null)
})

test('a join is tried again after no answer or a busy server, never after a refusal', () => {
  for (const status of [0, 429, 500, 502, 503]) assert.equal(joinMayWorkLater(status), true, status)
  for (const status of [400, 401, 403, 404, 409, 410, 422]) assert.equal(joinMayWorkLater(status), false, status)
})

test('a guest pass stays in this tab only and a broken one reads as none', () => {
  const storage = tabStorage()
  const { store } = storage
  assert.equal(readGuestPass(storage), null)
  rememberGuestPass({ pass: 'p', chatId: 'c', handle: '@bob' }, storage)
  assert.deepEqual(readGuestPass(storage), { pass: 'p', chatId: 'c', handle: '@bob' })
  store.set('mobius:chat-guest-pass', '{"pass":1}')
  assert.equal(readGuestPass(storage), null)
  forgetGuestPass(storage)
  assert.equal(readGuestPass(storage), null)
})

test('a used join link says so in plain words, preferring the server’s own', () => {
  assert.equal(guestJoinProblem(410, { detail: 'This link was used already.' }), 'This link was used already.')
  assert.match(guestJoinProblem(410, null), /used already or has expired/)
  assert.match(guestJoinProblem(404, null), /deleted/)
})

test('a refused chat grant means the access ended; other failures do not', () => {
  for (const status of [401, 403, 404, 410]) assert.equal(grantRefused(`Chat grant failed (${status})`), true)
  assert.equal(grantRefused('Chat grant failed (500)'), false)
  assert.equal(grantRefused(new Error('offline')), false)
  assert.equal(grantRefused(undefined), false)
})

test('a received chat has ended only when its host said so, not when the owner’s own sign-in ran out', () => {
  assert.equal(shareEnded('Chat grant failed (410)'), true)
  assert.equal(shareEnded('Chat grant failed (404)'), true)
  for (const status of [401, 403, 500, 502]) assert.equal(shareEnded(`Chat grant failed (${status})`), false)
})

test('the public page keeps only allow-listed fields', () => {
  const view = publicChatView({
    title: 'Trip plan', running: true, owner_token: 'never',
    messages: [
      { cid: 'c1', role: 'user', ts: 1, author: { handle: '@alice', role: 'guest' }, text: 'Hi', thinking: 'secret' },
      { cid: 'c2', role: 'assistant', ts: 2, author: null, text: 'Hello', tool_calls: [{}] },
      { cid: 'c3', role: 'tool', text: 'output' },
      { cid: 'c4', role: 'assistant', text: '' },
      { cid: 'c5', role: 'user', author: { handle: null, role: 'guest_agent', label: '@alice’s agent' }, text: 'Booked' },
    ],
  })
  assert.deepEqual(view, {
    title: 'Trip plan',
    messages: [
      { cid: 'c1', role: 'user', author: '@alice', markdown: false, text: 'Hi' },
      { cid: 'c2', role: 'assistant', author: '', markdown: true, text: 'Hello' },
      { cid: 'c5', role: 'user', author: '@alice’s agent', markdown: true, text: 'Booked' },
    ],
  })
})

// A stand-in EventSource: 1 is open or reconnecting, 2 is given up for good.
function fakeStreams() {
  const opened = []
  class Source {
    static CLOSED = 2
    constructor(url) { this.url = url; this.readyState = 1; opened.push(this) }
    close() { this.readyState = 2 }
    refuse() { this.readyState = 2; this.onerror() }
  }
  const waits = []
  return {
    opened, waits, Source,
    later: (run, ms) => { waits.push(ms); Source.run = run; return waits.length },
    cancel: () => { Source.run = null },
    retry: () => Source.run?.(),
  }
}

test('the public page reads again on a change, a drop and a reconnection', () => {
  const streams = fakeStreams()
  let reads = 0
  followPublicChat('/events', () => { reads += 1 }, streams)
  const [stream] = streams.opened
  stream.onopen()
  assert.equal(reads, 1, 'a change before the stream opened is read')
  stream.onmessage({ data: '{"type":"changed"}' })
  stream.onmessage({ data: '{"type":"gone"}' })
  stream.onmessage({ data: 'not json' })
  assert.equal(reads, 3)
  // A plain drop: the browser reconnects by itself.
  stream.onerror()
  assert.equal(reads, 4)
  assert.deepEqual(streams.waits, [])
})

test('a public page the server refused for a moment keeps following, and stops when asked', () => {
  const streams = fakeStreams()
  const stop = followPublicChat('/events', () => {}, streams)
  for (let i = 0; i < 6; i += 1) { streams.opened.at(-1).refuse(); streams.retry() }
  assert.deepEqual(streams.waits, [5000, 10000, 20000, 40000, 60000, 60000], 'less often each time')
  streams.opened.at(-1).onopen()
  streams.opened.at(-1).refuse()
  assert.equal(streams.waits.at(-1), 5000, 'an opened stream starts over')
  const before = streams.opened.length
  stop()
  streams.retry()
  assert.equal(streams.opened.length, before, 'nothing opens after it stops')
})
