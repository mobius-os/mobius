/* Settings → Shared folders keeps its saved counts for other browsers when the server cannot be read. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { QueryClient } from '@tanstack/react-query'
import { renderHook } from '../../components/ChatView/hooks/__tests__/react-hook-shim.mjs'
import SharedFoldersSummary from '../../components/SettingsView/SharedFoldersSummary.jsx'
import { publish } from '../sharedFolders/hostState.js'
import { setShimQueryClient } from './react-query-shim.mjs'

const tick = async () => { for (let i = 0; i < 5; i += 1) await new Promise(r => setTimeout(r, 0)) }
const labelOf = node => node?.props?.['aria-label']?.startsWith('Shared folders: ')
  ? node.props['aria-label']
  : [node?.props?.children].flat(3).filter(child => child?.props).map(labelOf).find(Boolean)

const ROW = ['settings', 'row', 'shared-folders']
const SAVED = { here: 0, elsewhere: 2, devices: 1, needsYou: 0 }
const failed = () => new Response('', { status: 503 })

/** The row over `saved`, reading the server through `read`; `comeBack` is the owner returning to the tab. */
async function openRow(t, { saved, read }) {
  const client = new QueryClient()
  setShimQueryClient(client)
  if (saved) client.setQueryData(ROW, saved)
  const page = Object.assign(new EventTarget(), { visibilityState: 'visible', createElement: () => ({}) })
  const hadDocument = Object.getOwnPropertyDescriptor(globalThis, 'document')
  Object.defineProperty(globalThis, 'document', { value: page, configurable: true })
  t.mock.method(globalThis, 'fetch', read)
  publish({ status: 'ready' })
  const summary = SharedFoldersSummary({ onOpen: () => {} })
  const view = renderHook(() => summary.type(summary.props))
  t.after(() => {
    view.unmount()
    if (hadDocument) Object.defineProperty(globalThis, 'document', hadDocument)
    else delete globalThis.document
  })
  const label = async () => {
    await tick()
    view.rerender()
    return labelOf(view.result.current)
  }
  return { client, label, comeBack: () => page.dispatchEvent(new Event('visibilitychange')) }
}

// The hook keeps the last answer for the page's lifetime, so the cases without one come first.
test('a failed read with nothing saved does not claim that nothing is shared', async t => {
  const { client, label } = await openRow(t, { read: async () => failed() })
  assert.equal(await label(), 'Shared folders: No folders on this browser. Other browsers couldn’t be checked.')
  assert.equal(client.getQueryData(ROW), undefined)
})

test('a failed read keeps the saved row', async t => {
  const { client, label } = await openRow(t, { saved: SAVED, read: async () => failed() })
  assert.equal(await label(), 'Shared folders: 2 folders on 1 browser')
  assert.deepEqual(client.getQueryData(ROW), SAVED)
})

test('an answer overtaken by a read that fails is neither shown nor saved as an empty list', async t => {
  const reads = []
  const { client, label, comeBack } = await openRow(t, { saved: SAVED, read: () => new Promise(done => reads.push(done)) })
  comeBack()
  await tick()
  assert.equal(reads.length, 2)
  reads[0](Response.json({ folders: [
    { id: 'a', state: 'ready', device: { id: 'laptop' } }, { id: 'b', state: 'ready', device: { id: 'laptop' } },
  ] }))
  await tick()
  reads[1](failed())
  assert.equal(await label(), 'Shared folders: 2 folders on 1 browser')
  assert.deepEqual(client.getQueryData(ROW), SAVED)
})

test('the next answer replaces the counts', async t => {
  const { client, label } = await openRow(t, { saved: SAVED, read: async () => Response.json({ folders: [] }) })
  assert.equal(await label(), 'Shared folders: Let agents use files on your devices')
  assert.equal(client.getQueryData(ROW).elsewhere, 0)
})
