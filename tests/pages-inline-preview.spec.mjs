/* Cold, warm and revised Pages previews in the mounted chat transcript. */
import { test, expect } from '@playwright/test'
import { emptyChatPage, installMockProviderUsage, runtimeSnapshot } from './_chatTestPrerequisites.mjs'
import * as workspace from '../frontend/src/components/Shell/paneModel.js'
import { seedWorkspace } from './_workspaceSeed.mjs'

test.use({ serviceWorkers: 'block', viewport: { width: 390, height: 844 } })

test('inline Pages previews skip the app-icon flash and reuse the last page while checking for updates', async ({ page }) => {
  const base = process.env.MOBIUS_URL || 'http://localhost:8001'
  const chatId = 'c0d0a123-8870-4c43-b2fa-1f3a19857751'
  const tab = { kind: 'chat', id: chatId }
  const state = workspace.setViewMode(workspace.setSingleScreen(workspace.seedFromFlatTabs([tab]), tab), 'single')
  await seedWorkspace(page, state)
  await page.route('**/api/apps/', route => route.fulfill({ json: [{ id: 432, slug: 'pages', name: 'Pages' }] }))
  await installMockProviderUsage(page)
  const link = label => `[${label}](/shell/?app=pages&intent=artifact:fixture-page)`
  const divider = ('\n\n' + 'Long transcript content to keep previews outside one another’s visible area. '.repeat(16)).repeat(4)
  const messages = [{
    role: 'assistant', id: 'preview-fixture', ts: 1700000000000, blocks: [],
    content: [link('After removal'), link('Updated visit'), link('Warm visit'), link('Cold visit'), 'End of transcript'].join(divider + '\n\n'),
  }]
  await page.route(url => url.pathname.startsWith(`/api/chats/${chatId}`), route => {
    const suffix = new URL(route.request().url()).pathname.split(chatId)[1]
    if (suffix === '/runtime') return route.fulfill({ json: runtimeSnapshot() })
    if (suffix === '/stream') return route.fulfill({ status: 204 })
    if (suffix) return route.continue()
    return route.fulfill({
      json: { id: chatId, title: 'Preview fixture', provider: 'codex',
        updated_at: '2025-01-01T00:00:00Z', has_assistant_turns: true,
        ...emptyChatPage({ messages, total: messages.length }) },
    })
  })

  let version = 1
  let checks = 0
  let removed = false
  const versionReads = []
  let resumeRecord
  let record = Promise.resolve()
  const holdRecord = () => { record = new Promise(resolve => { resumeRecord = resolve }) }
  holdRecord()
  await page.route('**/api/storage/apps/432/artifacts/fixture-page.json', async route => {
    checks += 1
    await record
    if (removed) return route.fulfill({ status: 404 })
    return route.fulfill({ json: { current_version: version } })
  })
  await page.route(/\/api\/storage\/apps\/432\/versions\/fixture-page\/v([12])\.html$/, route => {
    const n = new URL(route.request().url()).pathname.match(/v([12])\.html$/)[1]
    versionReads.push(n)
    return route.fulfill({ contentType: 'text/html', body: `<h1>Preview version ${n}</h1>` })
  })

  try {
    await page.goto(`${base}/shell/?chat=${chatId}`, { waitUntil: 'domcontentloaded' })
    const visual = label => page.locator('[data-chat-surface=painted] .md-app-card')
      .filter({ hasText: label }).locator('.md-app-card__visual')
    const view = async (label, below = null) => {
      const area = visual(label)
      await area.evaluate((element, below) => {
        const transcript = element.closest('.chat__scroll')
        const pane = transcript.getBoundingClientRect()
        const delta = element.getBoundingClientRect().top - (below === null ? pane.top + 100 : pane.bottom + below)
        transcript.dispatchEvent(new WheelEvent('wheel', { deltaY: delta, bubbles: true }))
        transcript.scrollTop += delta
      }, below)
      return area
    }
    const ready = area => area.frameLocator('iframe:not(.md-app-card__preview-staging)').getByRole('heading')
    const cold = await view('Cold visit', 120)
    await expect.poll(() => checks).toBe(1)
    expect(await cold.evaluate(el => el.getBoundingClientRect().top - el.closest('.chat__scroll').getBoundingClientRect().bottom))
      .toBeGreaterThan(0)
    const height = await cold.evaluate(el => el.offsetHeight)
    await expect(cold.locator('.md-app-card__preview-fallback')).toHaveCount(0)
    await expect(cold.locator('iframe')).toHaveCount(0)
    const prefetched = page.waitForResponse('**/api/storage/apps/432/versions/fixture-page/v1.html')
    resumeRecord()
    await prefetched
    await expect(cold.locator('iframe')).toHaveCount(0)
    await view('Cold visit')
    await expect(ready(cold)).toHaveText('Preview version 1')
    expect(await cold.evaluate(el => el.offsetHeight)).toBe(height)
    await expect(cold.locator('iframe')).toHaveAttribute('sandbox', '')

    holdRecord()
    const warm = await view('Warm visit')
    await expect.poll(() => checks).toBe(2)
    await expect(ready(warm)).toHaveText('Preview version 1')
    expect(versionReads).toEqual(['1'])
    const warmChecked = page.waitForResponse('**/api/storage/apps/432/artifacts/fixture-page.json')
    resumeRecord()
    await warmChecked

    holdRecord()
    const updated = await view('Updated visit')
    await expect.poll(() => checks).toBe(3)
    await expect(ready(updated)).toHaveText('Preview version 1')
    version = 2
    resumeRecord()
    await expect(ready(updated)).toHaveText('Preview version 2')
    await expect(updated.locator('iframe')).toHaveCount(1)
    expect(versionReads).toEqual(['1', '2'])

    holdRecord()
    const deleted = await view('After removal')
    await expect.poll(() => checks).toBe(4)
    await expect(ready(deleted)).toHaveText('Preview version 2')
    removed = true
    resumeRecord()
    await expect(deleted.locator('iframe')).toHaveCount(0)
    await expect(deleted.locator('.md-app-card__preview-fallback')).toHaveCount(1)
  } finally {
    resumeRecord?.()
  }
})

test('a link to a missing app becomes an ordinary link only after app lookup settles', async ({ page }) => {
  const base = process.env.MOBIUS_URL || 'http://localhost:8001'
  const chatId = 'c0d0a123-8870-4c43-b2fa-1f3a19857752'
  await installMockProviderUsage(page)
  let releaseApps
  const appsHeld = new Promise(resolve => { releaseApps = resolve })
  await page.route('**/api/apps/', async route => {
    await appsHeld
    await route.fulfill({ json: [] })
  })
  await page.route(url => url.pathname.startsWith(`/api/chats/${chatId}`), route => {
    const suffix = new URL(route.request().url()).pathname.split(chatId)[1]
    if (suffix === '/runtime') return route.fulfill({ json: runtimeSnapshot() })
    if (suffix === '/stream') return route.fulfill({ status: 204 })
    if (suffix) return route.continue()
    return route.fulfill({ json: {
      id: chatId, title: 'Missing app fixture', provider: 'codex',
      updated_at: '2025-01-01T00:00:00Z', has_assistant_turns: true,
      ...emptyChatPage({ messages: [{ role: 'assistant', id: 'missing-app', ts: 1700000000000, blocks: [],
        content: '[Missing page](/shell/?app=pages&intent=artifact:fixture-page)' }], total: 1 }),
    } })
  })
  try {
    await page.goto(`${base}/shell/?chat=${chatId}`, { waitUntil: 'domcontentloaded' })
    const visual = page.locator('[data-chat-surface=painted] .md-app-card__visual')
    await expect(visual).toBeVisible()
    await expect(visual.locator('iframe, .md-app-card__preview-fallback')).toHaveCount(0)
    releaseApps()
    await expect(visual).toHaveCount(0)
    await expect(page.locator('[data-chat-surface=painted] .chat__reply').getByRole('link', { name: 'Missing page' })).toBeVisible()
  } finally {
    releaseApps()
  }
})
