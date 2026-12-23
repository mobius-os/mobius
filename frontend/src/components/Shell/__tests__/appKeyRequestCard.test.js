// An app's pending key request is asked in the moment: a dialog in the
// middle of that app's window while the owner looks at it, with Not now as
// the only way out. A new request never notifies; the server's
// key_requests_changed nudge makes the Shell re-read the vault's requests, so
// it shows without polling. It is drawn only while the owner can see it, so a
// card revealed later is a new one whose answers wait again. Guests:
// keyRequestSharedBrowserGuest.test.js.
import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import AppKeyRequestCard from '../../AppCanvas/AppKeyRequestCard.jsx'
import { KEYS_QUERY } from '../../SettingsView/keysQueries.js'
import { appQueries } from '../../../hooks/queries.js'

const TILES = { host: 'tiles.example.com', methods: ['GET'], paths: ['/*'] }
const appAsk = (app, key, extra = {}) => ({
  id: `${app}-${key}`, requester: 'app', app, app_name: `App ${app}`, key, reason: 'Fetch tiles', status: 'pending',
  ticket: `t-${key}`, sites: [TILES], inject: null, chat_id: null, key_exists: true, granted: false, ...extra,
})

// Rendered as an app already in view for a while (no grace left), unless a
// test passes dialogGraceMs itself.
function render(props, requests) {
  const client = new QueryClient()
  client.setQueryData(appQueries.list.key, [{ id: 7, name: 'Weather' }, { id: 8, name: 'Notes' }])
  client.setQueryData(KEYS_QUERY, { available: true, keys: [], requests })
  return renderToStaticMarkup(createElement(QueryClientProvider, { client },
    createElement(AppKeyRequestCard, { dialogGraceMs: 0, ...props })))
}

const waiting = [appAsk(7, 'maps'), appAsk(7, 'tiles'), appAsk(8, 'notes_api')]

afterEach(() => { delete globalThis.document })

test("a visible app asks its own pending request in a dialog, with no way to put it off", () => {
  const html = render({ appId: 7 }, waiting)
  // Modal to its own app's pane only, so a chat open beside the app stays usable.
  assert.match(html, /role="dialog" aria-modal="false" aria-label="Weather asks to use maps"/)
  assert.match(html, /<span>Let <\/span><strong>Weather<\/strong>/)
  assert.match(html, /<strong>maps<\/strong>/)
  assert.match(html, /Weather says:<\/span> Fetch tiles/)
  assert.doesNotMatch(html, /notes_api|Later/)
  assert.match(html, />Not now<\/button>/)
  assert.match(html, /One more request follows\./)
})

test('the dialog says what to weigh and that Not now is a no that stays', () => {
  const html = render({ appId: 7 }, [appAsk(7, 'maps')])
  assert.match(html, /Weather wants your maps key sent to tiles\.example\.com\. Allow only if you trust that website with it\./)
  assert.match(html, /Not now is a no: Weather can(&#x27;|')t ask for maps again until you let it in Settings › Keys\./)
  assert.doesNotMatch(html, /never sees the key/)
})

test('Not now and Allow start asleep, so a dialog appearing under the pointer takes no click', () => {
  const html = render({ appId: 7 }, [appAsk(7, 'maps')])
  assert.match(html, /aria-disabled="true"[^>]*>Not now<\/button>/)
  assert.match(html, /aria-disabled="true"[^>]*>Allow<\/button>/)
})

test("a key the owner doesn't have yet is asked first; the paste field comes after Continue", () => {
  const html = render({ appId: 7 }, [appAsk(7, 'maps', { key_exists: false })])
  assert.match(html, /<span>Let <\/span><strong>Weather<\/strong><span> use a key<\/span><span> on <\/span><strong>tiles\.example\.com<\/strong>/)
  assert.match(html, />Continue<\/button>/)
  assert.doesNotMatch(html, /type="password"|>Allow</)
})

test("another app's key keeps Allow behind \"Use <app>'s key anyway\"", () => {
  const html = render({ appId: 7 }, [appAsk(7, 'maps', { key_origin: { app: 8, name: 'maps' } })])
  assert.match(html, /<summary>Use Notes(&#x27;|')s key anyway<\/summary>/)
  assert.doesNotMatch(html, />Allow<\/button>/)
})

test('the card is not drawn while something else is over the app, so it waits afresh once uncovered', () => {
  assert.equal(render({ appId: 7, covered: true }, waiting), '')
})

test('the card is not drawn while the page is hidden, so it waits afresh when the owner comes back', () => {
  globalThis.document = { visibilityState: 'hidden' }
  assert.equal(render({ appId: 7 }, waiting), '')
  globalThis.document = { visibilityState: 'visible' }
  assert.match(render({ appId: 7 }, waiting), /role="dialog"/)
})

test('an app with nothing pending shows no card', () => {
  assert.equal(render({ appId: 9 }, waiting), '')
})

test('a fresh value reaching four sites names two in its line and lists all four under Details', () => {
  const site = host => ({ host, methods: ['GET'], paths: ['/v1/*'] })
  const grants = {
    sites: [site('one.example')],
    apps: [{ id: 7, sites: [site('two.example'), site('three.example')], paused: false },
           { id: 8, sites: [site('four.example')], paused: false }],
    agents: false,
  }
  const html = render({ appId: 7 }, [appAsk(7, 'demo-token', {
    id: '7-demo-token:renew', renew: true, granted: true, sites: [], key_grants: grants, key_access: 'a1',
  })])
  assert.match(html, /It(&#x27;|')s sent only to one\.example, two\.example and 2 more\./)
  const details = html.slice(html.indexOf('<details'))
  for (const host of ['one', 'two', 'three', 'four']) {
    assert.match(details, new RegExp(`<li>${host}\\.example /v1/\\* · GET</li>`))
  }
})

// The dialog makes everything else in its pane inert. Two copies over one app
// each make the other inert, so neither can be answered: only AppCanvas, which
// knows what covers the app, may draw it.
test('only the app canvas draws the dialog, so two modals never lock each other out', async () => {
  const { readFile } = await import('node:fs/promises')
  const source = name => readFile(new URL(name, import.meta.url), 'utf8')
  assert.doesNotMatch(await source('../Shell.jsx'), /AppKeyRequestCard/)
  assert.equal((await source('../../AppCanvas/AppCanvas.jsx')).match(/<AppKeyRequestCard\b/g)?.length, 1)
})

// The dialog holds inert what its pane held when it opened. A rebuild swaps in
// a new frame without closing the dialog, so every frame version must sit in
// the one stable branch it holds, never beside it.
test('every app frame version sits in the one branch the dialog holds inert', async () => {
  const { readFile } = await import('node:fs/promises')
  const canvas = await readFile(new URL('../../AppCanvas/AppCanvas.jsx', import.meta.url), 'utf8')
  assert.match(canvas, /<div className="canvas-frames">\s*\{frameVersions\.map\(\(v\) => \{[^]*?<iframe\b[^]*?\}\)\}\s*<\/div>/)
})

test('a request whose key the app marked a spot for leaves the dialog for that spot, in the page', () => {
  const spot = { id: 'spot-1', key: 'maps', rect: { top: 120, left: 24, width: 480 } }
  const html = render({ appId: 7, spots: [spot] }, [appAsk(7, 'maps')])
  // No dimmed dialog over the app; the spot layer lets every other tap through.
  assert.doesNotMatch(html, /aria-modal|role="dialog"/)
  assert.match(html, /class="app-key-request app-key-request--spots"/)
  // A spot for another key changes nothing.
  assert.match(render({ appId: 7, spots: [{ ...spot, key: 'tiles' }] }, [appAsk(7, 'maps')]), /role="dialog" aria-modal="false"/)
  // A withdrawn one (the owner moved to another page) keeps its key's
  // request out of the dialog until the page marks a spot again.
  const away = render({ appId: 7, spots: [{ ...spot, rect: null }] }, [appAsk(7, 'maps')])
  assert.doesNotMatch(away, /role="dialog"|app-key-request__card/)
  // A spot in an area too short to answer in (an 85 px inset scroller): the dialog instead.
  const short = { ...spot, clip: { top: 100, left: 0, bottom: 185, right: 390, room: 85 } }
  assert.match(render({ appId: 7, spots: [short] }, [appAsk(7, 'maps')]), /role="dialog" aria-modal="false"/)
})

test('an app just come into view gets time to mark its spots before a request opens the dialog', () => {
  const spot = { id: 'spot-1', key: 'maps', rect: { top: 120, left: 24, width: 480 } }
  // No spot yet: nothing flashes up over the loading app.
  assert.doesNotMatch(render({ appId: 7, dialogGraceMs: 3000 }, [appAsk(7, 'maps')]), /role="dialog"/)
  // A spotted request shows in its spot straight away; one without waits.
  const html = render({ appId: 7, spots: [spot], dialogGraceMs: 3000 }, [appAsk(7, 'maps'), appAsk(7, 'tiles')])
  assert.doesNotMatch(html, /aria-modal|role="dialog"/)
  assert.match(html, /class="app-key-request app-key-request--spots"/)
})
