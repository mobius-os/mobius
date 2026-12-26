/** Cold viewed-image loads must reveal once, after decode fixes final layout. */
import { test, expect } from '@playwright/test'
import { readFileSync } from 'node:fs'
import { runtimeSnapshot } from './_chatTestPrerequisites.mjs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'
const CHAT_ID = '70000000-0000-4000-8000-000000000008'
const IMAGE = readFileSync(new URL('./fixtures/viewed-image-800x600.png', import.meta.url))

test.use({ serviceWorkers: 'block' })

function chatListItem() {
  return {
    id: CHAT_ID,
    title: 'Viewed image layout fixture',
    created_at: '2026-07-29T00:00:00Z',
    updated_at: '2026-07-29T00:00:00Z',
    activity_at: '2026-07-29T00:00:00Z',
    pinned_at: null,
    created_by_app_id: null,
    has_messages: true,
    running: false,
  }
}

async function verifyColdImageLayout(page, viewport) {
  await page.setViewportSize(viewport)
  await page.addInitScript(chatId => {
    localStorage.setItem('moebius_active_chat', chatId)
  }, CHAT_ID)

  await page.route(/\/api\/chats(?:\?.*)?$/, route => {
    if (route.request().method() !== 'GET') return route.fallback()
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify([chatListItem()]),
    })
  })
  await page.route(new RegExp(`/api/chats/${CHAT_ID}(?:\\?.*)?$`), route => {
    if (route.request().method() !== 'GET') return route.fallback()
    const messages = [
      { role: 'user', content: 'Please inspect the image.', ts: 1700000000000, blocks: [] },
      {
        role: 'assistant',
        content: '',
        ts: 1700000000001,
        blocks: [{
          type: 'tool',
          tool: 'ViewImage',
          input: `/data/chats/${CHAT_ID}/media/cold.png`,
          output: '',
          status: 'done',
          tool_use_id: 'cold-viewed-image',
        }, {
          type: 'text',
          content: 'Now a capture of the page.',
        }, {
          type: 'tool',
          tool: 'mcp__mobius_control__screenshot',
          input: 'route=/shell/',
          output: 'Saved.',
          saved_image: 'cold.png',
          status: 'done',
          tool_use_id: 'cold-screenshot',
        }],
      },
    ]
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        messages,
        total: messages.length,
        offset: 0,
        ...runtimeSnapshot(),
      }),
    })
  })
  await page.route(new RegExp(`/api/chats/${CHAT_ID}/stream$`), route =>
    route.fulfill({ status: 204, body: '' }))
  await page.route(new RegExp(`/api/chats/${CHAT_ID}/media-token$`), route =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ token: 'cold-image-token' }),
    }))

  let markImageRequested
  let releaseImage
  const imageRequested = new Promise(resolve => { markImageRequested = resolve })
  const imageGate = new Promise(resolve => { releaseImage = resolve })
  await page.route(new RegExp(`/api/chats/${CHAT_ID}/media/cold\\.png(?:\\?.*)?$`), async route => {
    markImageRequested()
    await imageGate
    return route.fulfill({
      status: 200,
      contentType: 'image/png',
      body: IMAGE,
    })
  })

  await page.goto(`${BASE}/shell/?chat=${encodeURIComponent(CHAT_ID)}`, {
    waitUntil: 'domcontentloaded',
  })
  const painted = page.locator('[data-chat-surface="painted"]')
  // A finished reply keeps what it looked at in its one block of work.
  const fold = painted.locator('.chat__reply-fold .chat__activity-header')
  await fold.click()
  await expect(fold).toHaveAttribute('aria-expanded', 'true')
  // There the picture sits in a strip under its activity line and loads
  // without another tap (#2569); opening that line adds only its path.
  const line = painted.getByRole('button', { name: 'Viewed an image', exact: true })
  await expect(line).toBeVisible({ timeout: 10_000 })
  const strip = painted.locator('.chat__viewed-strip')
  await strip.evaluate(element => {
    window.__stripHeights = []
    window.__stripObserver = new ResizeObserver(entries => {
      window.__stripHeights.push(Math.round(entries[0].contentRect.height))
    })
    window.__stripObserver.observe(element)
  })
  await imageRequested
  await expect(strip.getByRole('img', { name: 'cold.png, loading' })).toBeVisible()
  // One sample while the picture is still held back, so the check below spans
  // its arrival.
  await expect.poll(() => page.evaluate(() => window.__stripHeights.length)).toBeGreaterThan(0)
  const stripBefore = await strip.boundingBox()

  await line.click()
  await expect(painted.getByText(`/data/chats/${CHAT_ID}/media/cold.png`, { exact: true })).toBeVisible()

  // A screenshot step has no tile, so it opens onto its picture.
  const step = painted.locator('.chat__reply-fold-body .chat__tool--image')
  const toggle = step.locator('.chat__tool-header')
  await expect(toggle).toBeVisible()
  const detail = step.locator('.chat__tool-detail')
  await detail.evaluate(element => {
    window.__viewedImageHeights = []
    window.__viewedImageObserver = new ResizeObserver(entries => {
      window.__viewedImageHeights.push(Math.round(entries[0].contentRect.height))
    })
    window.__viewedImageObserver.observe(element)
  })

  const before = await toggle.boundingBox()
  expect(before).not.toBeNull()
  await toggle.click()

  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  await expect(toggle).toHaveAttribute('aria-busy', 'true')
  await expect(detail).toBeHidden()
  await expect(detail.locator('img')).toHaveCount(0)
  releaseImage()

  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  await expect(toggle).not.toHaveAttribute('aria-busy', /.+/)
  await expect(strip.getByRole('button', { name: 'Open cold.png preview' })).toBeVisible()
  const preview = detail.getByRole('button', { name: 'Open cold.png preview' })
  await expect(preview).toBeVisible()
  await expect(preview).toBeEnabled()
  await expect(preview.locator('img')).toHaveAttribute('width', '800')
  await expect(preview.locator('img')).toHaveAttribute('height', '600')
  await page.evaluate(() => new Promise(resolve =>
    requestAnimationFrame(() => requestAnimationFrame(resolve))))

  const after = await toggle.boundingBox()
  expect(after).not.toBeNull()
  expect(Math.abs(after.y - before.y)).toBeLessThanOrEqual(0.5)

  const { heights, stripHeights } = await page.evaluate(() => {
    window.__viewedImageObserver.disconnect()
    window.__stripObserver.disconnect()
    return { heights: window.__viewedImageHeights, stripHeights: window.__stripHeights }
  })
  // The strip holds its height from first paint, so the arriving picture
  // moves nothing.
  expect(stripBefore.height).toBeGreaterThan(0)
  expect((await strip.boundingBox()).height).toBe(stripBefore.height)
  expect(new Set(stripHeights).size).toBe(1)
  const firstExpanded = heights.findIndex(height => height > 0)
  expect(firstExpanded).toBeGreaterThanOrEqual(0)
  const expansion = heights.slice(firstExpanded)
  expect(new Set(expansion).size).toBe(1)
}

for (const [surface, viewport] of [
  ['desktop', { width: 1180, height: 820 }],
  ['phone', { width: 390, height: 844 }],
]) {
  test(`a cold viewed image reveals at final height on ${surface}`, async ({ page }) => {
    await verifyColdImageLayout(page, viewport)
  })
}
