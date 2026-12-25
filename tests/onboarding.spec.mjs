import { test, expect } from '@playwright/test'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'
const SCREEN_COUNT = 12

// Keep the browser's first-run requests inside this isolated test case.
test.use({ serviceWorkers: 'block' })

async function openGuide(page) {
  let completed = false
  let completions = 0

  await page.addInitScript(() => {
    if (sessionStorage.getItem('onboarding-test-started')) return
    localStorage.removeItem('mobius:walkthrough-completed')
    sessionStorage.setItem('onboarding-test-started', '1')
  })
  await page.route(/\/api\/owner\/walkthrough$/, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ completed, completed_at: completed ? new Date().toISOString() : null }),
  }))
  await page.route(/\/api\/owner\/walkthrough\/complete$/, route => {
    completions += 1
    completed = true
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ completed: true, completed_at: new Date().toISOString() }),
    })
  })
  await page.route(/\/api\/auth\/providers\/status$/, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: '{}',
  }))

  await page.goto(`${BASE}/shell/`)
  const guide = page.getByRole('dialog', { name: /./ }).filter({ has: page.locator('.wt__bars') })
  await expect(guide).toBeVisible()
  return { guide, completionCount: () => completions }
}

const listing = (repository, id, name) => ({ repository, manifest: { id, name, icon: 'icon.png' } })
const LISTINGS = { items: [
  listing('mobius-os/app-memory', 'memory', 'Memory'),
  // Someone else's app may use the same id; the guide installs ours.
  listing('someone/app-memory', 'memory', 'Memory'),
] }

async function stubStore(page) {
  await page.route(/\/api\/community\/apps\?/, route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(LISTINGS) }))
  await page.route(/\/api\/proxy\?/, route => route.fulfill({ status: 404, body: '' }))
}

async function goToScreen(guide, name) {
  await guide.getByRole('button', { name: `Go to ${name}` }).click()
}

test('a new owner can move through the guide and finish it', async ({ page }) => {
  const { guide, completionCount } = await openGuide(page)
  await expect(guide).toHaveAttribute('aria-modal', 'true')
  await expect(guide.getByRole('heading', { name: /Welcome to Möbius/ })).toBeFocused()
  await expect(guide.getByRole('button', { name: /^Go to / })).toHaveCount(SCREEN_COUNT)

  await guide.getByRole('button', { name: 'Continue', exact: true }).click()
  await expect(guide.getByRole('heading', { name: /Say what you need/ })).toBeFocused()
  await guide.getByRole('button', { name: 'Back' }).click()
  await expect(guide.getByRole('heading', { name: /Welcome to Möbius/ })).toBeVisible()

  for (let step = 1; step < SCREEN_COUNT; step += 1) await guide.getByRole('button', { name: 'Continue', exact: true }).click()
  await expect(guide.getByRole('heading', { name: /Good luck/ })).toBeVisible()
  await guide.getByRole('button', { name: 'Finish guide' }).click()
  await expect(guide).toHaveCount(0)
  await expect.poll(completionCount).toBe(1)

  const refreshedStatus = page.waitForResponse(response => new URL(response.url()).pathname === '/api/owner/walkthrough')
  await page.reload()
  await refreshedStatus
  await expect(page.locator('.shell')).toBeVisible()
  await expect(guide).toHaveCount(0)
})

test('the guide is a modal: Tab stays inside, and Escape dismisses it like the close button', async ({ page }) => {
  const { guide, completionCount } = await openGuide(page)
  for (let press = 0; press < 30; press += 1) {
    await page.keyboard.press('Tab')
    expect(await guide.evaluate(card => card.contains(document.activeElement))).toBe(true)
  }
  await page.keyboard.press('Escape')
  await expect(guide).toHaveCount(0)
  await expect.poll(completionCount).toBe(1)
})

test('mobile guide fills the screen and keeps Continue reachable', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 700 })
  const { guide } = await openGuide(page)
  await goToScreen(guide, 'Meet your agent')
  await goToScreen(guide, 'App Store')
  await expect(guide.getByRole('button', { name: 'Continue', exact: true })).toBeInViewport()
  await expect(guide.getByRole('button', { name: 'Dismiss welcome' })).toBeInViewport()
  await guide.getByRole('button', { name: 'Continue', exact: true }).click()
  await expect(guide.getByRole('heading', { name: /Collaboration apps/ })).toBeVisible()
})

test('short landscape keeps guide actions and dismissal reachable', async ({ page }) => {
  await page.setViewportSize({ width: 700, height: 360 })
  const { guide, completionCount } = await openGuide(page)
  await expect(guide.getByRole('button', { name: 'Continue', exact: true })).toBeInViewport()
  await expect(guide.getByRole('button', { name: 'Dismiss welcome' })).toBeInViewport()
  await guide.getByRole('button', { name: 'Dismiss welcome' }).click()
  await expect(guide).toHaveCount(0)
  await expect.poll(completionCount).toBe(1)
})

test('installing an app installs it directly, with no check or confirmation first', async ({ page }) => {
  await stubStore(page)
  const requests = []
  let release
  const held = new Promise(resolve => { release = resolve })
  await page.route(/\/api\/apps\/(preview|install)$/, async route => {
    const request = route.request()
    requests.push({ path: new URL(request.url()).pathname.split('/').pop(), body: request.postDataJSON() })
    await held
    return route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ warnings: [] }) })
  })
  const { guide } = await openGuide(page)
  await goToScreen(guide, 'Make it yours')
  await guide.getByRole('button', { name: 'Install Memory' }).click()
  await expect.poll(() => requests.length).toBe(1)
  // One install request, no preview and no reviewed digest; what an app may do is asked at first open.
  expect(requests[0].path).toBe('install')
  expect(requests[0].body).toEqual({ manifest_url: 'https://raw.githubusercontent.com/mobius-os/app-memory/main/mobius.json' })
  await expect(page.getByRole('alertdialog')).toHaveCount(0)
  release()
})

test('the guide asks for the apps again until the Store answers', async ({ page }) => {
  await stubStore(page)
  let tries = 0
  // The newest route answers first; the first request fails.
  await page.route(/\/api\/community\/apps\?/, route => {
    tries += 1
    return tries === 1 ? route.fulfill({ status: 503, body: '' }) : route.fallback()
  })
  const { guide } = await openGuide(page)
  await goToScreen(guide, 'Make it yours')
  await expect(guide.getByRole('button', { name: 'Install Memory' })).toHaveAttribute('aria-disabled', 'false', { timeout: 15_000 })
  await expect(guide.getByText('App Store listings are not loading right now.')).toHaveCount(0)
  expect(tries).toBeGreaterThan(1)
})

async function stubIdentity(page, identity) {
  let current = identity
  await page.route(/\/api\/identity$/, route => route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(current) }))
  await page.route(/\/api\/identity\/profile$/, route => {
    current = { ...current, profile: { ...current.profile, handle: route.request().postDataJSON().handle } }
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(current) })
  })
}

// The full validated shape the shell's account parser accepts (lib/mobiusAccount.js parseIdentity).
const linked = handle => ({
  account_mode: 'linked',
  account_unavailable: false,
  member_since: null,
  deployments: [{ id: 'local', name: 'My Möbius', status: 'Active', url: 'http://localhost:8000', region: null, current: true }],
  profile: { user_id: 'u1', email: 'ada@example.com', handle, avatar_url: null },
})

test('an owner who arrives with a handle is welcomed back and can skip to agent setup', async ({ page }) => {
  await stubIdentity(page, linked('ada'))
  const { guide } = await openGuide(page)
  await expect(guide.getByRole('note')).toContainText('Welcome back, @ada.')
  // While the handle form is open, the note and the skip step aside together.
  await guide.getByRole('button', { name: 'Change', exact: true }).click()
  await expect(guide.getByRole('note')).toHaveCount(0)
  await expect(guide.getByRole('button', { name: 'Skip to agent setup' })).toHaveCount(0)
  await guide.getByRole('button', { name: 'Cancel' }).click()
  await expect(guide.getByRole('note')).toContainText('Welcome back, @ada.')
  await guide.getByRole('button', { name: 'Skip to agent setup' }).click()
  await expect(guide.getByRole('heading', { name: /Bring your/ })).toBeFocused()
})

test('claiming a handle in the guide does not turn a new owner into a returning one', async ({ page }) => {
  await stubIdentity(page, linked(null))
  const { guide } = await openGuide(page)
  await expect(guide.getByRole('note')).toHaveCount(0)
  await guide.getByLabel('Choose your handle').fill('ada')
  await guide.getByRole('button', { name: 'Claim handle' }).click()
  await expect(guide.getByText('@ada')).toBeVisible()
  await expect(guide.getByRole('note')).toHaveCount(0)
  await expect(guide.getByRole('button', { name: 'Skip to agent setup' })).toHaveCount(0)
  // Leaving the screen and coming back keeps it that way.
  await guide.getByRole('button', { name: 'Continue', exact: true }).click()
  await guide.getByRole('button', { name: 'Back' }).click()
  await expect(guide.getByRole('note')).toHaveCount(0)
})

test('a short desktop window keeps the chat preview reachable instead of squashing it', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 640 })
  const { guide } = await openGuide(page)
  await goToScreen(guide, 'Meet your agent')
  const preview = guide.locator('.wt-chatmock')
  // The preview's 334px floor renders at 300px under the shell's whole-pixel
  // desktop density; either way it is not squashed.
  expect(await preview.evaluate(element => element.offsetHeight)).toBeGreaterThanOrEqual(300)
  const composer = guide.locator('.wt-chatmock__composer')
  await composer.scrollIntoViewIfNeeded()
  await expect(composer).toBeInViewport()
  const [inner, outer] = [await composer.boundingBox(), await preview.boundingBox()]
  expect(inner.y + inner.height).toBeLessThanOrEqual(outer.y + outer.height + 1)
})
