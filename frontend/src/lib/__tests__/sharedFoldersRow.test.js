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

test('a failed read keeps the saved row, and the next answer replaces it', async t => {
  const client = new QueryClient()
  setShimQueryClient(client)
  client.setQueryData(['settings', 'row', 'shared-folders'], { here: 0, elsewhere: 2, devices: 1, needsYou: 0 })
  const page = Object.assign(new EventTarget(), { visibilityState: 'visible', createElement: () => ({}) })
  const hadDocument = Object.getOwnPropertyDescriptor(globalThis, 'document')
  Object.defineProperty(globalThis, 'document', { value: page, configurable: true })
  let up = false
  t.mock.method(globalThis, 'fetch', async () => up ? Response.json({ folders: [] }) : new Response('', { status: 503 }))

  publish({ status: 'ready' })
  const summary = SharedFoldersSummary({ onOpen: () => {} })
  const view = renderHook(() => summary.type(summary.props))
  t.after(() => {
    view.unmount()
    if (hadDocument) Object.defineProperty(globalThis, 'document', hadDocument)
    else delete globalThis.document
  })
  await tick()
  view.rerender()
  assert.equal(labelOf(view.result.current), 'Shared folders: 2 folders on 1 browser')

  up = true
  page.dispatchEvent(new Event('visibilitychange'))
  await tick()
  view.rerender()
  assert.equal(labelOf(view.result.current), 'Shared folders: No folders shared')
})
