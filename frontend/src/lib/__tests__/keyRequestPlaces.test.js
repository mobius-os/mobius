// Key requests are asked in the moment: an agent's on the card saved in the
// chat that asked, an app's in a dialog over the asking app, with the app
// list marking an app whose request waits and Settings › Keys listing the
// agents' requests it answers. The over-app card shows only that app's
// pending asks.
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const {
  appKeyRequestsToShow, appsWaitingForKeys, settingsKeyRequests, keySpotFromMessage, placeAppKeyRequests, keySpotCardBox,
} = await vite.ssrLoadModule('/src/lib/keyRequestPlaces.js')
const { requestAppPaused } = await vite.ssrLoadModule('/src/lib/keysSettingsText.js')
after(() => vite.close())

const TILES = { host: 'tiles.example.com', methods: ['GET'], paths: ['/*'] }
const agentAsk = {
  id: 'agent-maps', requester: 'agent', app: null, key: 'maps', sites: [TILES],
  status: 'pending', ticket: 't1', chat_id: 'chat-1', key_exists: true,
}
const appAsk = (app, key, extra = {}) => ({
  id: `${app}-${key}`, requester: 'app', app, key, status: 'pending', ticket: `t-${key}`, sites: [TILES], ...extra,
})

test("an app's window shows only that app's pending requests", () => {
  const data = { requests: [appAsk(7, 'maps'), appAsk(8, 'other'), appAsk(7, 'old', { status: 'denied' }), agentAsk] }
  assert.deepEqual(appKeyRequestsToShow(data, 7).map(r => r.id), ['7-maps'])
  // The shell names apps by string id in its tabs.
  assert.deepEqual(appKeyRequestsToShow(data, '7').map(r => r.id), ['7-maps'])
  assert.deepEqual(appKeyRequestsToShow(undefined, 7), [])
})

test('the app list marks every app with a pending request, and no agent or answered one', () => {
  const data = { requests: [appAsk(7, 'maps'), appAsk(8, 'old', { status: 'denied' }), appAsk(9, 'x'), agentAsk] }
  assert.deepEqual([...appsWaitingForKeys(data)].sort(), ['7', '9'])
  assert.deepEqual([...appsWaitingForKeys(undefined)], [])
})

test("Settings › Keys answers every waiting agent request, whatever became of its chat's card", () => {
  const chatless = { ...agentAsk, id: 'agent-old', chat_id: null }
  const data = { requests: [appAsk(7, 'maps'), { ...agentAsk, chat_id: 'chat-1' }, chatless, { ...chatless, id: 'agent-no', status: 'denied' }] }
  assert.deepEqual(settingsKeyRequests(data).map(r => r.id), [agentAsk.id, 'agent-old'])
  assert.deepEqual(settingsKeyRequests(undefined), [])
})

test('a switched-off app asking for more websites is marked paused on its card', () => {
  const keyList = [{ name: 'maps', grants: { apps: [{ id: 7, sites: [], paused: true }] } }]
  assert.equal(requestAppPaused(keyList, appAsk(7, 'maps')), true)
  assert.equal(requestAppPaused(keyList, appAsk(8, 'maps')), false)
  assert.equal(requestAppPaused(undefined, appAsk(7, 'maps')), false)
})

// -- spots an app marks in its own page (runtime/keySpots.js) ------------------------

const spotMessage = (extra = {}) => ({
  type: 'moebius:key-spot', id: 'spot-1', key: 'slack-app-token', rect: { top: 120, left: 24, width: 520 }, ...extra,
})

test("a frame's spot is read only when every field is a spot's", () => {
  assert.deepEqual(keySpotFromMessage(spotMessage()),
    { id: 'spot-1', key: 'slack-app-token', rect: { top: 120, left: 24, width: 520 } })
  assert.deepEqual(keySpotFromMessage(spotMessage({ rect: null })), { id: 'spot-1', key: 'slack-app-token', rect: null })
  // A spot above the view (scrolled past) still counts: its card scrolls with the page.
  assert.equal(keySpotFromMessage(spotMessage({ rect: { top: -300, left: 0, width: 300 } })).rect.top, -300)
  for (const bad of [
    { type: 'moebius:other' },
    { id: 'x' }, { id: 7 }, { key: '' }, { key: '../keys' }, { key: 7 },
    { rect: { top: 'a', left: 0, width: 1 } }, { rect: { top: 0, left: 0, width: 0 } },
    { rect: { top: 1e9, left: 0, width: 10 } }, { rect: undefined },
  ]) assert.equal(keySpotFromMessage(spotMessage(bad)), null, JSON.stringify(bad))
})

test('a request whose key has a spot is drawn there; any other keeps the dialog, alone', () => {
  const spot = { id: 'spot-1', key: 'slack-app-token', rect: { top: 0, left: 0, width: 400 } }
  const app = appAsk(30, 'slack-app-token')
  const config = appAsk(30, 'slack-config-token')
  assert.deepEqual(placeAppKeyRequests([app], [spot]), { dialog: null, more: 0, inSpots: [{ request: app, spot }] })
  // No spot ever marked for its key: the dialog as before.
  assert.deepEqual(placeAppKeyRequests([config], [spot]), { dialog: config, more: 0, inSpots: [] })
  // A spot the page withdrew (the owner went to another page) still claims its
  // key: the request waits for a spot to come back instead of following the
  // owner as a dialog, while other requests are asked as usual.
  const gone = { ...spot, rect: null }
  assert.deepEqual(placeAppKeyRequests([app], [gone]), { dialog: null, more: 0, inSpots: [] })
  assert.deepEqual(placeAppKeyRequests([app, config], [gone]), { dialog: config, more: 0, inSpots: [] })
  // Marked again (a new spot for the same key): drawn there.
  const back = { ...spot, id: 'spot-2' }
  assert.deepEqual(placeAppKeyRequests([app], [gone, back]), { dialog: null, more: 0, inSpots: [{ request: app, spot: back }] })
  // The modal dialog is the only question while it shows.
  assert.deepEqual(placeAppKeyRequests([app, config], [spot]), { dialog: config, more: 0, inSpots: [] })
  assert.deepEqual(placeAppKeyRequests([], [spot]), { dialog: null, more: 0, inSpots: [] })
  // An app just come into view: the unspotted one waits, the spotted one shows.
  assert.deepEqual(placeAppKeyRequests([app, config], [spot], { holdDialog: true }), { dialog: null, more: 0, inSpots: [{ request: app, spot }] })
  assert.deepEqual(placeAppKeyRequests([config], [spot], { holdDialog: true }), { dialog: null, more: 0, inSpots: [] })
})

test("a spot's card keeps the spot's place but never gets too narrow or leaves the canvas", () => {
  assert.deepEqual(keySpotCardBox({ top: 40, left: 24, width: 520 }, 800), { top: 40, left: 24, width: 520 })
  // A narrow spot still gets a readable card, pulled back from the right edge.
  assert.deepEqual(keySpotCardBox({ top: 40, left: 700, width: 60 }, 800), { top: 40, left: 512, width: 280 })
  // A canvas narrower than the minimum: the card takes what there is.
  assert.deepEqual(keySpotCardBox({ top: 0, left: -50, width: 400 }, 250), { top: 0, left: 8, width: 234 })
})
