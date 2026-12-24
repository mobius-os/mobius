// Key requests are asked in the moment: an agent's on the card saved in the
// chat that asked, an app's in a dialog over the asking app, with the app
// list marking an app whose request waits and Settings › Keys listing the
// agents' requests it answers. The over-app card shows only that app's
// pending asks.
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { appKeyRequestsToShow, appsWaitingForKeys, settingsKeyRequests } = await vite.ssrLoadModule('/src/lib/keyRequestPlaces.js')
const { keySpotFromMessage, recordKeySpot, forgetKeySpots, liveKeySpots } = await vite.ssrLoadModule('/src/lib/frameKeySpots.js')
const { placeAppKeyRequests, keySpotCardBox, keySpotCardMaxHeight } = await vite.ssrLoadModule('/src/lib/keySpotPlacement.js')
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
    { id: 'spot-1', key: 'slack-app-token', rect: { top: 120, left: 24, width: 520 }, clip: null })
  assert.deepEqual(keySpotFromMessage(spotMessage({ rect: null })), { id: 'spot-1', key: 'slack-app-token', rect: null, clip: null })
  // The part of the page the spot shows in, below the app's own header.
  const clip = { top: 56, left: 0, bottom: 800, right: 390 }
  assert.deepEqual(keySpotFromMessage(spotMessage({ clip })).clip, clip)
  // How tall that part is while fully in view, when the frame says.
  assert.deepEqual(keySpotFromMessage(spotMessage({ clip: { ...clip, room: 744 } })).clip, { ...clip, room: 744 })
  // Scrolled wholly out of its container: an empty clip still counts.
  assert.deepEqual(keySpotFromMessage(spotMessage({ clip: { ...clip, bottom: 56 } })).clip, { ...clip, bottom: 56 })
  // A spot above the view (scrolled past) still counts: its card scrolls with the page.
  assert.equal(keySpotFromMessage(spotMessage({ rect: { top: -300, left: 0, width: 300 } })).rect.top, -300)
  for (const bad of [
    { type: 'moebius:other' },
    { id: 'x' }, { id: 7 }, { key: '' }, { key: '../keys' }, { key: 7 },
    { rect: { top: 'a', left: 0, width: 1 } }, { rect: { top: 0, left: 0, width: 0 } },
    { rect: { top: 1e9, left: 0, width: 10 } }, { rect: undefined },
    { clip: { top: 0, left: 0, bottom: 'a', right: 10 } }, { clip: { top: 50, left: 0, bottom: 10, right: 10 } },
    { clip: { top: 0, left: 0, bottom: 10 } },
    { clip: { top: 0, left: 0, bottom: 10, right: 10, room: -1 } }, { clip: { top: 0, left: 0, bottom: 10, right: 10, room: 'tall' } },
  ]) assert.equal(keySpotFromMessage(spotMessage(bad)), null, JSON.stringify(bad))
})

test('a request whose key has a spot is drawn there; any other keeps the dialog, alone', () => {
  const spot = { id: 'spot-1', key: 'slack-app-token', rect: { top: 0, left: 0, width: 400 } }
  const app = appAsk(30, 'slack-app-token')
  const config = appAsk(30, 'slack-config-token')
  assert.deepEqual(placeAppKeyRequests([app], [spot]), { dialog: null, more: 0, inSpots: [{ request: app, spot }], moved: [] })
  // No spot ever marked for its key: the dialog as before.
  assert.deepEqual(placeAppKeyRequests([config], [spot]), { dialog: config, more: 0, inSpots: [], moved: [] })
  // A spot the page withdrew (the owner went to another page) still claims its
  // key: the request waits for a spot to come back instead of following the
  // owner as a dialog, while other requests are asked as usual.
  const gone = { ...spot, rect: null }
  assert.deepEqual(placeAppKeyRequests([app], [gone]), { dialog: null, more: 0, inSpots: [], moved: [] })
  assert.deepEqual(placeAppKeyRequests([app, config], [gone]), { dialog: config, more: 0, inSpots: [], moved: [] })
  // Marked again (a new spot for the same key): drawn there.
  const back = { ...spot, id: 'spot-2' }
  assert.deepEqual(placeAppKeyRequests([app], [gone, back]), { dialog: null, more: 0, inSpots: [{ request: app, spot: back }], moved: [] })
  // The modal dialog is the only question while it shows.
  assert.deepEqual(placeAppKeyRequests([app, config], [spot]), { dialog: config, more: 0, inSpots: [], moved: [] })
  assert.deepEqual(placeAppKeyRequests([], [spot]), { dialog: null, more: 0, inSpots: [], moved: [] })
  // An app just come into view: the unspotted one waits, the spotted one shows.
  assert.deepEqual(placeAppKeyRequests([app, config], [spot], { holdDialog: true }), { dialog: null, more: 0, inSpots: [{ request: app, spot }], moved: [] })
  assert.deepEqual(placeAppKeyRequests([config], [spot], { holdDialog: true }), { dialog: null, more: 0, inSpots: [], moved: [] })
})

test("a spot's card keeps the spot's place but never gets too narrow or leaves the canvas", () => {
  assert.deepEqual(keySpotCardBox({ top: 40, left: 24, width: 520 }, 800), { top: 40, left: 24, width: 520 })
  // A narrow spot still gets a readable card, pulled back from the right edge.
  assert.deepEqual(keySpotCardBox({ top: 40, left: 700, width: 60 }, 800), { top: 40, left: 512, width: 280 })
  // A canvas narrower than the minimum: the card takes what there is.
  assert.deepEqual(keySpotCardBox({ top: 0, left: -50, width: 400 }, 250), { top: 0, left: 8, width: 234 })
})

test("a spot's card stays between the sides of the container the spot scrolls in", () => {
  const clip = { top: 56, left: 40, bottom: 800, right: 400 }
  // A narrow spot widens inside its container, not past its edge.
  assert.deepEqual(keySpotCardBox({ top: 100, left: 300, width: 60 }, 800, clip), { top: 100, left: 120, width: 280 })
  // A container narrower than the minimum: the card takes its width.
  assert.deepEqual(keySpotCardBox({ top: 100, left: 60, width: 100 }, 800, { ...clip, right: 240 }), { top: 100, left: 40, width: 200 })
  // The canvas margin still applies at the canvas edge.
  assert.deepEqual(keySpotCardBox({ top: 0, left: 0, width: 300 }, 390, { ...clip, left: 0, right: 390 }), { top: 0, left: 8, width: 300 })
})

test("spots belong to the document that marked them: a promotion or a reload starts afresh", () => {
  const first = { id: 'spot-1', key: 'slack-app-token', rect: { top: 40, left: 0, width: 300 }, clip: null }
  // The outgoing frame (version 3, document 11) and the incoming one
  // (version 4, document 12) both number their first spot spot-1.
  let spots = recordKeySpot(new Map(), 3, 11, first)
  spots = recordKeySpot(spots, 4, 12, { ...first, rect: { top: 90, left: 0, width: 300 } })
  const [live] = liveKeySpots(spots, 3)
  assert.deepEqual([live.doc, live.version, live.generation, live.rect.top], ['3:11', 3, 11, 40])
  // Promoted: the same spot id, now another document, so another card,
  // whose height reports reach version 4's document.
  const [promoted] = liveKeySpots(spots, 4)
  assert.equal(promoted.id, live.id)
  assert.notEqual(promoted.doc, live.doc)
  assert.deepEqual([promoted.version, promoted.generation, promoted.rect.top], [4, 12, 90])

  // The same version reloaded (a new document): its old spots are forgotten,
  // so one its page no longer marks can't place or hold back a request.
  spots = forgetKeySpots(spots, 4)
  assert.deepEqual(liveKeySpots(spots, 4), [])
  assert.equal(forgetKeySpots(spots, 9), spots)
  // A report the new document makes is its own, never merged with an older one's.
  const old = recordKeySpot(recordKeySpot(new Map(), 4, 12, { ...first, id: 'spot-2', rect: null }), 4, 12, first)
  const fresh = recordKeySpot(old, 4, 13, first)
  assert.deepEqual(liveKeySpots(fresh, 4).map(spot => [spot.doc, spot.id]), [['4:13', 'spot-1']])
})

test("a spot scrolled out of its container's sides keeps its place, so its card is cut there", () => {
  const clip = { top: 56, left: 16, bottom: 800, right: 374 }
  // Wholly past the right edge (the next step of a sideways setup).
  assert.deepEqual(keySpotCardBox({ top: 100, left: 390, width: 326 }, 390, clip), { top: 100, left: 390, width: 326 })
  // Half scrolled out to the left: it moves with the page rather than jumping in.
  assert.deepEqual(keySpotCardBox({ top: 100, left: -150, width: 326 }, 390, clip), { top: 100, left: -150, width: 326 })
  // A narrow spot wholly out to the left: its wider card grows further left,
  // so none of it reaches back over the current step.
  assert.deepEqual(keySpotCardBox({ top: 100, left: -120, width: 60 }, 390, clip), { top: 100, left: -340, width: 280 })
  // Back inside: pulled within the container's sides as before.
  assert.deepEqual(keySpotCardBox({ top: 100, left: 32, width: 326 }, 390, clip), { top: 100, left: 32, width: 326 })
})

test("a spot's card never runs past the bottom of the part of the page it shows in, so its form scrolls on a swipe", () => {
  // A 360 x 520 phone with a 56 px header; the spot's top at y 150: the card
  // ends at the bottom of the screen, and the rest of its form scrolls inside.
  const clip = { top: 56, left: 0, bottom: 520, right: 360 }
  const at = top => ({ top, left: 16, width: 328 })
  assert.equal(keySpotCardMaxHeight(at(150), clip), 370)
  // Scrolled up with the page, it has more room.
  assert.equal(keySpotCardMaxHeight(at(60), clip), 460)
  // Its top under the app's header: as far as the bottom still.
  assert.equal(keySpotCardMaxHeight(at(20), clip), 500)
  // A spot near the bottom is a short window, never one reaching below the
  // screen: swiping on it still reaches its answers, and the page, swiped
  // above it, brings the rest up.
  assert.equal(keySpotCardMaxHeight(at(480), clip), 40)
  // Scrolled below the view: nothing of it shows.
  assert.equal(keySpotCardMaxHeight(at(560), clip), 0)
  // An older frame reports no clip: the canvas's height.
  assert.equal(keySpotCardMaxHeight(at(150), null), '100%')
})

test('a spot in an area too short to answer in has its request asked in the dialog, until answered', () => {
  const app = appAsk(30, 'slack-app-token')
  const spot = room => ({ id: 'spot-1', key: 'slack-app-token', rect: { top: 20, left: 0, width: 300 }, clip: { top: 0, left: 0, bottom: room, right: 390, room } })
  // An 85 px inset scroller: the card would fill it with nowhere to swipe beside it.
  assert.deepEqual(placeAppKeyRequests([app], [spot(85)]), { dialog: app, more: 0, inSpots: [], moved: ['30-slack-app-token:t-slack-app-token'] })
  // Room enough: in the page, as before; an older frame that reports no room too.
  assert.deepEqual(placeAppKeyRequests([app], [spot(200)]), { dialog: null, more: 0, inSpots: [{ request: app, spot: spot(200) }], moved: [] })
  const older = { ...spot(85), clip: { top: 0, left: 0, bottom: 85, right: 390 } }
  assert.deepEqual(placeAppKeyRequests([app], [older]).inSpots.length, 1)
  // Once moved, it stays in the dialog even when the area grows again.
  const inDialog = new Set(['30-slack-app-token:t-slack-app-token'])
  assert.deepEqual(placeAppKeyRequests([app], [spot(600)], { inDialog }), { dialog: app, more: 0, inSpots: [], moved: [] })
  // A new ask of the same key (a new ticket) is placed afresh.
  const again = appAsk(30, 'slack-app-token', { ticket: 't-2' })
  assert.equal(placeAppKeyRequests([again], [spot(600)], { inDialog }).inSpots.length, 1)
  // While an app has just come into view the dialog still waits.
  assert.deepEqual(placeAppKeyRequests([app], [spot(85)], { holdDialog: true }).dialog, null)
})
