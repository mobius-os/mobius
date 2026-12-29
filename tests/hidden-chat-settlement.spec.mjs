import { test, expect } from '@playwright/test'
import { attachCleanup, createTaggedChat } from './_chatTracker.mjs'
import * as paneModel from '../frontend/src/components/Shell/paneModel.js'
import { runtimeSnapshot } from './_chatTestPrerequisites.mjs'
import { seedWorkspace } from './_workspaceSeed.mjs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'
attachCleanup()
test.use({ serviceWorkers: 'block', viewport: { width: 1400, height: 900 } })

test('returning to a retained hidden chat settles a missed terminal stream event', async ({ page }) => {
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  const a = await createTaggedChat(page, 'hidden-settlement')
  const b = await createTaggedChat(page, 'visible-sibling')
  let ws = paneModel.setViewMode(paneModel.seedFromFlatTabs([
    { kind: 'chat', id: a.id }, { kind: 'chat', id: b.id },
  ]), 'panes')
  ws = paneModel.moveTab(ws, `chat:${b.id}`, { root: true, edge: 'right' })
  ws = paneModel.focusPane(ws, 'p0')
  await seedWorkspace(page, ws)
  await page.addInitScript(({ chatId }) => {
    const realFetch = window.fetch.bind(window)
    const encoder = new TextEncoder()
    window.fetch = (input, init) => {
      const path = new URL(String(input?.url || input), location.origin).pathname
      if (path === '/api/events/system' || path === `/api/chats/${chatId}/stream`) {
        return Promise.resolve(new Response(new ReadableStream({
          start(controller) {
            const emit = event => controller.enqueue(encoder.encode(`data: ${JSON.stringify(event)}\n\n`))
            if (path === '/api/events/system') {
              window.emitSettlementEvent = emit
              // With no buffer allowance, desiredSize < 0 while an emitted
              // event is still waiting for the shell to read it.
              window.settlementEventsUnread = () => controller.desiredSize < 0
            } else {
              emit({ type: 'thinking', content: 'Waiting for the saved result.' })
              emit({ type: 'catch_up_done' })
              // Deliberately never deliver the terminal event or close this stream.
            }
          },
        }, { highWaterMark: 0 }), { headers: { 'Content-Type': 'text/event-stream' } }))
      }
      return realFetch(input, init)
    }
  }, { chatId: a.id })

  let running = true
  let messages = [{
    role: 'user', content: 'Run the settlement check', ts: 1700001000000,
    blocks: [{ type: 'text', content: 'Run the settlement check' }],
  }]
  let idleRuntimeReads = 0
  await page.route(new RegExp(`/api/chats/${a.id}(?:\\?.*)?$`), route => {
    if (route.request().method() !== 'GET') return route.fallback()
    return route.fulfill({ json: {
      id: a.id, title: 'Hidden settlement', provider: 'codex',
      messages, total: messages.length, offset: 0,
      ...runtimeSnapshot({ running }),
      run_id: 'settlement-run-1',
    } })
  })
  await page.route(new RegExp(`/api/chats/${a.id}/runtime(?:\\?.*)?$`), route => {
    if (!running && messages.length > 1) idleRuntimeReads += 1
    // The real runtime keeps run_id after running flips false; it identifies
    // the run that settled, which is how a hidden chat notices completion.
    return route.fulfill({
      json: { ...runtimeSnapshot({ running }), run_id: 'settlement-run-1' },
    })
  })
  await page.clock.install()
  await page.goto(`${BASE}/shell/?chat=${a.id}`, { waitUntil: 'domcontentloaded' })
  const surface = page.locator(`[data-tab-key="chat:${a.id}"]`)
  await expect(surface.getByRole('textbox', { name: 'Message Möbius…' })).toBeVisible()
  await expect(surface.locator('.chat__stop')).toBeVisible()
  await expect(surface.locator('.chat__activity--running')).toBeVisible()
  await page.waitForFunction(() => typeof window.emitSettlementEvent === 'function')
  await page.evaluate(chatId => {
    window.retainedSettlementRoot = document.querySelector(`[data-tab-key="chat:${chatId}"] .chat`)
  }, a.id)
  expect(await page.evaluate(() => Boolean(window.retainedSettlementRoot))).toBe(true)
  await page.locator('[data-pane-strip="p1"]').getByRole('button', { name: 'Focus pane' }).click()
  // The wrapper keeps its box; the browser skips what is in it.
  await expect(surface.locator('.chat')).toBeHidden()

  // Freeze interval recovery: only the observed finish + reveal can settle this
  // test, not a later runtime polling tick masking broken event wiring.
  await page.clock.pauseAt(new Date(Date.now() + 1000))
  messages = [...messages, {
    role: 'assistant', content: 'The saved final answer.', ts: 1700001000001,
    blocks: [{ type: 'text', content: 'The saved final answer.' }],
  }]
  running = false
  await page.evaluate(chatId => window.emitSettlementEvent({ type: 'chat_run_finished', chatId }), a.id)
  // The shell reads system events only after its on-open chat-list read
  // settles, which under CI load can outlast the click below. Then the reveal
  // settles the chat through its own detail read and this test would no longer
  // be about a finish observed while hidden. Wait until the shell has read it.
  await page.waitForFunction(() => window.settlementEventsUnread() === false)
  await page.getByRole('button', { name: 'Show all panes' }).click()
  await expect.poll(() => idleRuntimeReads).toBeGreaterThan(0)
  await expect(surface.getByText('The saved final answer.', { exact: true })).toBeVisible()
  await expect(surface.locator('.chat__stop')).toHaveCount(0)
  await expect(surface.locator('.chat__activity--running')).toHaveCount(0)
  expect(await page.evaluate(chatId => (
    window.retainedSettlementRoot === document.querySelector(`[data-tab-key="chat:${chatId}"] .chat`)
  ), a.id)).toBe(true)
})
