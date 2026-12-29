import { composerValue, composerSelection, expectComposerValue } from './_composer.mjs'
/**
 * Navigation and back button behavior tests.
 *
 * Tests the useNavigation hook: back button between chats, back from app
 * canvas to chat, drawer open/close via back, and pushState/popstate handling.
 *
 * Run:  scripts/playwright-local.sh --allow-local-e2e tests/navigation.spec.mjs
 */
import { test, expect } from '@playwright/test'
import * as paneModel from '../frontend/src/components/Shell/paneModel.js'
import { installMockProviderUsage, runtimeSnapshot, emptyChatPage } from './_chatTestPrerequisites.mjs'
import { waitForChatShell, waitForComposerSendable } from './_chatSession.mjs'
import { seedWorkspace } from './_workspaceSeed.mjs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'
const NAV_CHATS = [
  ['10000000-0000-4000-8000-000000000001', 'Navigation Alpha'],
  ['10000000-0000-4000-8000-000000000002', 'Navigation Beta'],
  ['10000000-0000-4000-8000-000000000003', 'Navigation Gamma'],
].map(([id, title], index) => ({
  id,
  title,
  created_at: `2026-01-01T00:00:0${index}Z`,
  updated_at: `2026-01-01T00:00:0${index}Z`,
  activity_at: `2026-01-01T00:00:0${index}Z`,
  pinned_at: null,
  created_by_app_id: null,
  has_messages: true,
  running: false,
}))

function emptyChatDetail() {
  return {
    ...emptyChatPage(),
    session_id: null,
    provider: 'codex',
    created_by_app_id: null,
    agent_settings_json: { model: 'gpt-5.6-sol' },
    effective_agent_settings: { model: 'gpt-5.6-sol', effort: 'medium' },
    has_assistant_turns: false,
    auto_resume_on_limit: false,
    auto_resume_on_restart: true,
    updated_at: '2026-01-01T00:02:00Z',
  }
}

// A chat opened with history must carry the full chat-detail contract too, or
// the shell never reaches display-ready and the launch cover keeps the page.
function navChatDetail(id, assistantContent = 'Fixture response') {
  return {
    ...emptyChatDetail(),
    messages: [
      { role: 'user', content: `Open ${id}`, ts: 1700000000000, blocks: [] },
      { role: 'assistant', content: assistantContent, ts: 1700000000001, blocks: [] },
    ],
    total: 2,
    has_assistant_turns: true,
  }
}

function createdChat(id, timestamp = '2026-01-01T00:02:00Z') {
  return {
    id,
    title: 'New chat',
    created_at: timestamp,
    updated_at: timestamp,
    activity_at: timestamp,
    pinned_at: null,
    created_by_app_id: null,
    has_messages: false,
    running: false,
    messages: [],
    detail: emptyChatDetail(),
  }
}

async function seedDurableNewChatDraft(page, { chatId, input, status = 'failed' }) {
  // Seed the independent store to completion on this origin before the app
  // boots. The later NewChatLanding read must not race the fixture's put.
  await page.goto(`${BASE}/manifest.webmanifest`, { waitUntil: 'domcontentloaded' })
  await page.evaluate(async ({ id, draftInput, intentStatus }) => {
    sessionStorage.setItem('new-chat-intent', JSON.stringify({
      chatId: id,
      status: intentStatus,
    }))
    // Deliberately omit sessionStorage draft:<id>. This models a quota or
    // privacy-mode write failure where the independent durable write won.
    const raw = JSON.stringify({
      type: 'mobius-composer-draft',
      version: 2,
      updated_at: Date.now(),
      input: draftInput,
      attachments: [],
    })
    await new Promise((resolve, reject) => {
      const request = indexedDB.open('mobius-owner-drafts', 1)
      request.onupgradeneeded = () => {
        if (!request.result.objectStoreNames.contains('drafts-v1')) {
          request.result.createObjectStore('drafts-v1')
        }
      }
      request.onerror = () => reject(request.error)
      request.onsuccess = () => {
        const transaction = request.result.transaction('drafts-v1', 'readwrite')
        transaction.objectStore('drafts-v1').put(raw, id)
        transaction.oncomplete = resolve
        transaction.onerror = () => reject(transaction.error)
        transaction.onabort = () => reject(transaction.error)
      }
    })
  }, { id: chatId, draftInput: input, intentStatus: status })
}

/** Click the Settings entry in the drawer; assumes drawer is open. */
async function navigateToSettings(page) {
  const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
  await navigation.getByRole('button', { name: 'Settings', exact: true }).click()
  await expect(page.locator('.settings')).toBeVisible()
}

// New Chat owns the canonical composer before and after row allocation.
function newChatSurface(page, chatId = null) {
  return page.locator(chatId
    ? `[data-chat-surface="painted"][data-chat-id="${chatId}"]`
    : '[data-chat-surface="painted"]')
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

async function setup(
  page,
  viewport = { width: 412, height: 915 },
  {
    assistantContent = 'Fixture response',
    chatDetailGate = null,
    chats = NAV_CHATS,
    detailForChat = null,
    chatListResponder = null,
    chatPatchResponder = null,
  } = {},
) {
  await page.setViewportSize(viewport)

  await page.route('**/api/auth/providers/status', route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    json: {
      claude: { name: 'Claude Code', configured: false, authenticated: false },
      codex: { name: 'Codex', configured: true, authenticated: true, error: null },
    },
  }))

  await installMockProviderUsage(page)

  // Navigation is a client-side contract. Seed an explicit active chat and
  // mock the complete chat surface so the suite neither reads nor borrows
  // rows from any backend database.
  await page.addInitScript(chatId => {
    localStorage.setItem('moebius_active_chat', chatId)
  }, chats[0].id)
  await page.route(/\/api\/chats(?:\?.*)?$/, route => {
    if (route.request().method() !== 'GET') return route.fallback()
    if (chatListResponder) return chatListResponder(route)
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(chats),
    })
  })
  await page.route(/\/api\/chats\/([0-9a-f-]+)(?:\?.*)?$/, route => {
    if (route.request().method() === 'PATCH' && chatPatchResponder) {
      return chatPatchResponder(route)
    }
    if (route.request().method() !== 'GET') return route.fallback()
    const id = new URL(route.request().url()).pathname.split('/').pop()
    // Capture the body when the request begins. A delayed cold read represents
    // that older server snapshot; later reads may observe a message accepted
    // while it was in flight without rewriting history inside the fixture.
    const detail = detailForChat ? detailForChat(id) : navChatDetail(id, assistantContent)
    const fulfill = () => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(detail),
    })
    return chatDetailGate?.id === id
      ? chatDetailGate.wait.then(fulfill)
      : fulfill()
  })
  await page.route('**/test-image.svg', route => route.fulfill({
    status: 200,
    contentType: 'image/svg+xml',
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60"><rect width="80" height="60" fill="#567"/></svg>',
  }))

  // Intercept agent routes.
  await page.route(/\/api\/chats\/[0-9a-f-]+\/messages$/, route =>
    route.fulfill({ status: 202, body: '{}' })
  )
  await page.route(/\/api\/chats\/[0-9a-f-]+\/stream$/, route =>
    route.fulfill({ status: 204, body: '' })
  )
  await page.route(/\/api\/chats\/[0-9a-f-]+\/runtime(?:\?.*)?$/, route => {
    if (route.request().method() !== 'GET') return route.fallback()
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ...runtimeSnapshot(),
        active_goal_objective: null,
        updated_at: null,
      }),
    })
  })
  await page.route('**/api/chat/stop', route =>
    route.fulfill({ status: 200, body: '{}' })
  )

  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await waitForChatShell(page, { painted: false })
}

for (const mode of ['single', 'panes']) {
  for (const outcome of ['success', 'error', 'ordinary']) {
    test(`provider callback provenance controls stale reload precedence (${mode}, ${outcome})`, async ({ page }) => {
      await setup(page, { width: 1512, height: 911 })
      // Chrome exists only for a genuinely tiled workspace. Merely setting
      // viewMode='panes' on one leaf still paints a full-bleed Settings tab.
      let callbackWorkspace = paneModel.setViewMode(
        paneModel.seedFromFlatTabs([
          { kind: 'chat', id: NAV_CHATS[0].id },
          ...(mode === 'panes' ? [{ kind: 'chat', id: NAV_CHATS[1].id }] : []),
        ]),
        mode,
      )
      if (mode === 'panes') {
        callbackWorkspace = paneModel.moveTab(
          callbackWorkspace, `chat:${NAV_CHATS[1].id}`,
          { root: true, edge: 'right' },
        )
        callbackWorkspace = paneModel.focusPane(callbackWorkspace, 'p0')
        expect(Object.keys(callbackWorkspace.panes)).toHaveLength(2)
      }
      await page.evaluate(([key, blob, chatId]) => {
        localStorage.setItem(key, blob)
        sessionStorage.setItem('shell-reload', JSON.stringify({
          activeView: 'chat', activeChatId: chatId, destinationClaimed: true,
        }))
      }, [
        paneModel.STORAGE_KEY,
        paneModel.serializeWorkspace(callbackWorkspace),
        NAV_CHATS[0].id,
      ])

      const query = outcome === 'success'
        ? 'section=ai-providers&mobius_enroll_return=1'
        : outcome === 'error'
          ? 'section=ai-providers&mobius_enroll_error=1'
          : 'section=ai-providers'
      if (outcome === 'ordinary') {
        await page.goto(`${BASE}/settings?${query}`, { waitUntil: 'domcontentloaded' })
      } else {
        let callbacks = 0
        await page.route('**/api/auth/provider/mobius/callback**', route => {
          callbacks += 1
          return route.fulfill({ status: 303, headers: { location: `/settings?${query}` }, body: '' })
        })
        await page.goto(`${BASE}/api/auth/provider/mobius/callback?code=mock&state=mock`, {
          waitUntil: 'domcontentloaded',
        })
        expect(callbacks).toBe(1)
      }

      if (outcome === 'ordinary') {
        await expect(page.locator('.settings')).not.toBeVisible()
        await expect(page.locator(`[data-chat-id="${NAV_CHATS[0].id}"][data-chat-surface="painted"]`)).toBeVisible()
      } else {
        await expect(page.locator('.settings')).toBeVisible()
        await expect(page.locator('#settings-ai-providers')).toBeFocused()
        if (mode === 'panes') {
          await expect(page.locator('.workspace__chrome')).toBeVisible()
          await expect(page.locator('.shell__settings-view[role="tabpanel"]')).toBeVisible()
          await expect(page.locator(`[data-chat-id="${NAV_CHATS[1].id}"][data-chat-surface="painted"]`)).toBeVisible()
        } else {
          await expect(page.locator('.workspace__chrome')).not.toBeVisible()
          const overlay = page.locator('.shell__settings-view.shell__view--active')
          await expect(overlay).toBeVisible()
          await expect(overlay).not.toHaveAttribute('role', 'tabpanel')
        }
      }
    })
  }
}

for (const width of [412, 1512]) {
  test(`the message composer has an unambiguous accessible name at ${width}px`, async ({ page }) => {
    await setup(page, { width, height: 915 })
    const composer = page.getByRole('textbox', { name: 'Message Möbius…', exact: true })
    const handoff = page.getByRole('textbox', { name: 'Preparing message input', exact: true })
    await expect(composer).toHaveCount(1)
    await expect(handoff).toHaveCount(1)
    await expect(handoff).toHaveAttribute('tabindex', '-1')
    // The temporary control must remain focusable for a synchronous touch
    // keyboard transfer; hiding or unmounting it would change that contract.
    await handoff.focus()
    await expect(handoff).toBeFocused()
    await composer.fill('Draft stays with the real composer')
    await expect(composer).toBeFocused()
    await expectComposerValue(composer, 'Draft stays with the real composer')
    await expect(handoff).toHaveValue('')
  })
}

/** Read the current navigation state from the app. */
async function getNavState(page) {
  return page.evaluate(() => {
    const painted = document.querySelector('[data-chat-surface="painted"]')
    const chatScroll = painted?.querySelector('.chat__scroll')
    const emptyWrap = painted?.querySelector('.chat__empty-wrap')
    const canvas = document.querySelector('.canvas')
    const drawer = document.querySelector('.drawer')

    return {
      hasChat: !!(chatScroll || emptyWrap),
      hasCanvas: !!canvas,
      drawerOpen: drawer?.classList.contains('drawer--open') ?? false,
      activeChatId: localStorage.getItem('moebius_active_chat'),
      url: window.location.pathname,
    }
  })
}

/** Navigate to a chat by clicking in the drawer. */
async function navigateToChat(page, index = 0) {
  const expectedChat = NAV_CHATS[index]
  if (!expectedChat) throw new Error(`No navigation fixture at index ${index}`)

  const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
  const target = navigation.getByRole('button', { name: expectedChat.title, exact: true })
  await target.click()
  await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
    .toBe(expectedChat.id)
  await page.waitForFunction(
    () => !document.querySelector('.settings')
      && !!(document.querySelector('[data-chat-surface="painted"] .chat__empty-wrap')
        || document.querySelector('[data-chat-surface="painted"] .chat__scroll')
        || document.querySelector('[data-chat-surface="painted"] .chat__form')),
    undefined,
    { timeout: 8000 }
  )
}

/** Navigate to an app by clicking in the drawer. */
async function navigateToApp(page, index = 0) {
  const clicked = await page.evaluate((idx) => {
    const appSection = document.querySelector('.drawer__group:last-of-type .drawer__scroll')
      || document.querySelectorAll('.drawer__scroll')[1]
    if (!appSection) return false
    const items = appSection.querySelectorAll('button')
    if (!items[idx]) return false
    items[idx].click()
    return true
  }, index)
  if (clicked) await expect(page.locator('.canvas')).toBeVisible()
}

/** Open the drawer via the toggle button (aria-expanded attribute). */
async function openDrawer(page) {
  const toggle = page.getByRole('button', { name: 'Toggle navigation' })
  if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click()
  await expect(toggle).toHaveAttribute('aria-expanded', 'true')
}

async function dispatchDrawerPointerGesture(page, {
  pointerId,
  points,
  terminal = 'pointerup',
  compatibilityClickSelector = null,
}) {
  await page.locator('.drawer').evaluate((drawer, gesture) => {
    const init = ([clientX, clientY]) => ({
      bubbles: true,
      cancelable: true,
      pointerId: gesture.pointerId,
      pointerType: 'touch',
      isPrimary: true,
      button: 0,
      clientX,
      clientY,
    })
    const [start, ...moves] = gesture.points
    drawer.dispatchEvent(new PointerEvent('pointerdown', init(start)))
    for (const point of moves) {
      drawer.dispatchEvent(new PointerEvent('pointermove', init(point)))
    }
    const end = gesture.points.at(-1)
    if (gesture.terminal) {
      drawer.dispatchEvent(new PointerEvent(gesture.terminal, init(end)))
    }
    if (gesture.compatibilityClickSelector) {
      drawer.querySelector(gesture.compatibilityClickSelector)?.dispatchEvent(
        new MouseEvent('click', { ...init(end), detail: 1 }),
      )
    }
  }, { pointerId, points, terminal, compatibilityClickSelector })
}

/** Close the modal drawer via the SCRIM — its canonical pointerdown-dismiss
 *  (Drawer.handleOverlayPointerDown → onClose). The drawer has no dedicated close
 *  control by owner decision; the exits are the scrim tap, the brand toggle, and
 *  Back.
 *  The scrim stays hit-testable while open, so close through it (matches test 22).
 *  Do NOT rewire this back to a toggle click. */
async function closeDrawerButton(page) {
  const toggle = page.getByRole('button', { name: 'Toggle navigation' })
  await expect(page.locator('.drawer-overlay')).toBeVisible()
  await page.locator('.drawer-overlay').click({ position: { x: 400, y: 300 } })
  await expect(toggle).toHaveAttribute('aria-expanded', 'false')
}

/** Close the drawer via the toggle button (without navigating). */
async function closeDrawerToggle(page) {
  const toggle = page.getByRole('button', { name: 'Toggle navigation' })
  const wasOpen = await toggle.getAttribute('aria-expanded') === 'true'
  await page.evaluate(() => {
    const btn = document.querySelector('[aria-expanded]')
    if (btn && btn.getAttribute('aria-expanded') === 'true') btn.click()
  })
  if (wasOpen) await expect(toggle).toHaveAttribute('aria-expanded', 'false')
}

/** Traverse shell history with history.back()/forward().
 *  Uses evaluate to fire within the SPA rather than Playwright's page.goBack
 *  which triggers a real page navigation.
 *
 *  history.back()/forward() are SPA-internal (pushState) transitions here, so
 *  there's no real document navigation to await — 'framenavigated' never
 *  fires for them. The actual completion signal is the resulting 'popstate'
 *  event; wait for that (registered before firing back/forward, since it can
 *  dispatch synchronously-ish) instead of guessing a flat delay is enough for
 *  the app's history listener + React to settle, then allow one settle frame
 *  for the render it triggers to commit. */
async function traverseHistory(page, direction) {
  await page.evaluate((dir) => {
    window.__navPopstateSeen = false
    window.addEventListener('popstate', () => { window.__navPopstateSeen = true }, { once: true })
    if (dir === 'back') history.back()
    else history.forward()
  }, direction)
  await page.waitForFunction(() => window.__navPopstateSeen === true, undefined, { timeout: 5000 })
  await page.evaluate(() => new Promise(r =>
    requestAnimationFrame(() => requestAnimationFrame(r))
  ))
}

const goBack = page => traverseHistory(page, 'back')
const goForward = page => traverseHistory(page, 'forward')

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

// These tests mock the network via page.route and assert no service-worker
// behavior. The real SW claims the page ~1s after load and its fetch handler
// bypasses page.route, silently un-mocking the API/stream contracts mid-test
// (the app-canvas and steer-queued specs both hit this class). Block it so
// the mocks stay authoritative for the whole test.
test.use({ serviceWorkers: 'block' })

test.describe('Navigation basics', () => {
  // The cold composer is revealed and editable before the chat's authoritative
  // read settles, but ChatView deliberately does not start a turn until that
  // activation is ready (#1281 retired #820's "send supersedes the cold read").
  // The draft typed early must survive, and once the read lands it sends
  // normally and the first user message is placed at the top.
  test('a first send typed during a cold activation waits for it and then lands', async ({ page }) => {
    let releaseChatDetail
    const wait = new Promise(resolve => { releaseChatDetail = resolve })
    let runtimeRunning = false
    let acceptedMessage = null
    const blank = {
      ...NAV_CHATS[0],
      title: 'Cold empty chat',
      has_messages: false,
    }

    await setup(page, undefined, {
      chats: [blank],
      detailForChat: () => ({
        ...emptyChatDetail(),
        messages: acceptedMessage ? [acceptedMessage] : [],
        total: acceptedMessage ? 1 : 0,
        running: runtimeRunning,
      }),
      chatDetailGate: { id: blank.id, wait },
    })

    let releaseStream
    const streamWait = new Promise(resolve => { releaseStream = resolve })
    let sendRequests = 0
    await page.route(/\/api\/chats\/[0-9a-f-]+\/runtime(?:\?.*)?$/, route => {
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          ...runtimeSnapshot({ running: runtimeRunning }),
          active_goal_objective: null,
          updated_at: null,
        }),
      })
    })
    await page.route(/\/api\/chats\/[0-9a-f-]+\/messages$/, route => {
      sendRequests += 1
      runtimeRunning = true
      const request = route.request().postDataJSON()
      acceptedMessage = {
        role: 'user',
        content: request.content,
        ts: Date.now(),
        cid: request.cid,
      }
      return route.fulfill({
        status: 202,
        contentType: 'application/json',
        body: JSON.stringify({
          status: 'started',
          message: acceptedMessage,
        }),
      })
    })
    await page.route(/\/api\/chats\/[0-9a-f-]+\/stream$/, async route => {
      await streamWait
      return route.fulfill({ status: 204, body: '' })
    })

    try {
      const painted = page.locator(
        `[data-chat-surface="painted"][data-chat-id="${blank.id}"]`,
      )
      const composer = painted
        .getByRole('textbox', { name: 'Message Möbius…' })
      await expect(composer).toBeVisible()
      await composer.fill('Visible after the cold read settles')
      await expect(painted.locator('.chat__send')).toBeDisabled()
      await composer.press('Enter')
      // Enter must not start a turn before activation has settled.
      await page.waitForTimeout(500)
      expect(sendRequests).toBe(0)
      await expectComposerValue(composer, 'Visible after the cold read settles')

      releaseChatDetail()
      await expect(painted.locator('.chat__send')).toBeEnabled()
      await composer.press('Enter')
      await expect.poll(() => sendRequests).toBe(1)

      const userRow = painted.locator('.chat__msg--user')
      await expect(userRow).toContainText('Visible after the cold read settles')
      await expect(userRow).toBeVisible()

      const position = await userRow.evaluate((row) => {
        const scroll = row.closest('.chat__scroll')
        return Math.round(row.getBoundingClientRect().top - scroll.getBoundingClientRect().top)
      })
      expect(position).toBeGreaterThanOrEqual(-2)
      expect(position).toBeLessThanOrEqual(10)
    } finally {
      releaseChatDetail()
      releaseStream()
    }
  })

  test('1. Initial state — chat view, URL is /shell/', async ({ page }) => {
    await setup(page)
    const state = await getNavState(page)
    expect(state.hasChat).toBe(true)
    expect(state.url).toBe('/shell/')
  })

  test('owner-input status is named and outranks the active-work dot', async ({ page }) => {
    const chats = NAV_CHATS.map((chat, index) => ({
      ...chat,
      ...runtimeSnapshot({ running: index < 2 }),
      owner_input_kind: index === 0 ? 'secure_input' : null,
    }))
    await setup(page, { width: 1512, height: 861 }, { chats })

    const navigation = page.getByRole('navigation', {
      name: 'Primary navigation',
    })
    // The status marker trails the title (#2290), so the row is announced
    // title first, then its state: "<title> Your input is needed".
    const waiting = navigation.getByRole('button', {
      name: `${chats[0].title} Your input is needed`,
      exact: true,
    })
    await expect(waiting.locator('.drawer__owner-input-dot')).toBeVisible()
    await expect(waiting.locator('.drawer__streaming-dot')).toHaveCount(0)

    const working = navigation.getByRole('button', {
      name: `${chats[1].title} Currently streaming`,
      exact: true,
    })
    await expect(working.locator('.drawer__streaming-dot')).toBeVisible()
    await expect(working.locator('.drawer__owner-input-dot')).toHaveCount(0)
  })

  test('2. Navigate between two chats — back returns to first', async ({ page }) => {
    await setup(page)
    const state1 = await getNavState(page)
    const firstChatId = state1.activeChatId

    // Open drawer and click a different chat.
    await openDrawer(page)
    await navigateToChat(page, 1)
    const state2 = await getNavState(page)

    // Should be on a different chat now.
    if (firstChatId && state2.activeChatId !== firstChatId) {
      // Go back.
      await goBack(page)
      const state3 = await getNavState(page)
      expect(state3.activeChatId).toBe(firstChatId)
    }
  })

  test('3. Drawer push-on-open is consumed by closeDrawer (history active index returns)', async ({ page }) => {
    // The drawer pushes a sentinel history entry on open so that the
    // browser back-gesture can be captured (and we keep `navTo` from
    // pushing per-nav, which is what made Chrome Android's BFCache
    // swipe-back animation show drawer pixels).
    //
    // Note: under Navigation API + intercept(), going back doesn't pop
    // the entry from history.length — it moves the active index back.
    // The test that matters for UX is `getNavState().drawerOpen` and
    // exit-on-back behavior, not history.length parity. We assert
    // that any DRAWER OPEN is paired with a CLOSE-BY-BACK such that
    // the user is returned to the same view they were on.
    await setup(page)
    const start = await getNavState(page)
    await openDrawer(page)
    expect((await getNavState(page)).drawerOpen).toBe(true)
    await closeDrawerButton(page)
    const end = await getNavState(page)
    expect(end.drawerOpen).toBe(false)
    expect(end.activeChatId).toBe(start.activeChatId)
    expect(end.hasChat).toBe(true)
  })

  test('chat image preview consumes Back without leaving the chat', async ({ page }) => {
    await setup(page, { width: 412, height: 915 }, {
      assistantContent: '![Navigation preview](/test-image.svg)',
    })
    const initial = await getNavState(page)
    const image = page.locator('[data-chat-surface="painted"] .md-image-frame')
    await expect(image).toBeEnabled()

    await image.click()
    await expect(page.getByRole('dialog', { name: 'Navigation preview' })).toBeVisible()
    await expect.poll(() => page.evaluate(() => history.state?.kind)).toBe('dismissible')

    await goBack(page)

    await expect(page.getByRole('dialog', { name: 'Navigation preview' })).toHaveCount(0)
    const afterBack = await getNavState(page)
    expect(afterBack.hasChat).toBe(true)
    expect(afterBack.activeChatId).toBe(initial.activeChatId)
  })

  test('4. Navigate chat -> app -> back returns to chat', async ({ page }) => {
    await setup(page)
    const initialState = await getNavState(page)
    expect(initialState.hasChat).toBe(true)

    // Try to navigate to an app.
    await openDrawer(page)
    await navigateToApp(page, 0)
    const appState = await getNavState(page)

    if (appState.hasCanvas) {
      // Back should return to chat.
      await goBack(page)
      const backState = await getNavState(page)
      expect(backState.hasChat).toBe(true)
    }
    // If no apps exist, the test passes vacuously.
  })
})

test('held chat cover suppresses stale floating actions while the destination settles', async ({ page }) => {
  let releaseChatDetail
  const wait = new Promise(resolve => { releaseChatDetail = resolve })
  await setup(page, { width: 1512, height: 861 }, {
    assistantContent: `Long outgoing answer. ${'Conversation content. '.repeat(900)}`,
    chatDetailGate: { id: NAV_CHATS[1].id, wait },
  })

  const painted = page.locator('[data-chat-surface="painted"]')
  const jump = painted.locator('.chat__jump-latest')
  // Activation settles by placing the reader again, so a scroll made before
  // then is replaced. Leave the tail only once the chat accepts a send.
  await waitForComposerSendable(painted)
  await painted.locator('.chat__scroll').evaluate(scroll => {
    scroll.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))
    scroll.scrollTop = 0
    scroll.dispatchEvent(new Event('scroll', { bubbles: true }))
  })
  await expect(jump).toBeVisible({ timeout: 3000 })

  const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
  await navigation.getByRole('button', { name: NAV_CHATS[1].title, exact: true }).click()
  await expect.poll(() => page.evaluate(() => ({
    held: document.querySelector('.shell__chat-view--held')?.dataset.chatId,
    staging: document.querySelector('.shell__chat-view--staging')?.dataset.chatId,
  }))).toEqual({
    held: NAV_CHATS[0].id,
    staging: NAV_CHATS[1].id,
  })

  const heldTransient = page.locator('.shell__chat-view--held .chat__floating-transients')
  await expect(heldTransient).toHaveCount(1)
  await expect(heldTransient).toBeHidden()
  await expect(page.locator('.shell__chat-view--held .chat__jump-latest')).toHaveCount(1)

  releaseChatDetail()
  await expect(page.locator('[data-chat-surface="painted"]'))
    .toHaveAttribute('data-chat-id', NAV_CHATS[1].id)
})

test.describe('Touch navigation', () => {
  test.use({ hasTouch: true, isMobile: true })

  for (const dismissal of ['toggle', 'outside', 'back', 'swipe']) {
    test(`drawer ${dismissal} dismissal restores a suspended empty composer`, async ({ page }) => {
      await setup(page)
      const composer = page.locator('[data-chat-surface="painted"] .chat__editor-content')
      const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
      const toggle = page.getByRole('button', { name: 'Toggle navigation' })
      await composer.focus()
      await expectComposerValue(composer, '')
      // A touch press preserves the field until the navigation boundary can
      // remember it; a synthetic mouse click would blur before that boundary.
      await toggle.tap()
      await expect(navigation).toBeFocused()
      await expect(composer).not.toBeFocused()
      await expect(page.getByRole('textbox', { name: 'Preparing message input' })).not.toBeFocused()
      if (dismissal === 'toggle') await toggle.tap()
      if (dismissal === 'outside') {
        await page.locator('.drawer-overlay').dispatchEvent('pointerdown', {
          pointerId: 81, pointerType: 'touch', isPrimary: true, button: 0,
        })
      }
      if (dismissal === 'back') await goBack(page)
      if (dismissal === 'swipe') {
        await dispatchDrawerPointerGesture(page, {
          pointerId: 82, points: [[230, 450], [170, 452], [90, 454]],
        })
      }
      await expect(toggle).toHaveAttribute('aria-expanded', 'false')
      await expect(composer).toBeFocused()
      await expectComposerValue(composer, '')
      expect((await getNavState(page)).activeChatId).toBe(NAV_CHATS[0].id)
    })
  }

  test('drawer dismissal leaves a previously unfocused saved draft keyboard closed', async ({ page }) => {
    await setup(page)
    const composer = page.locator('[data-chat-surface="painted"] .chat__editor-content')
    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    await composer.fill('Keep this draft without opening its keyboard')
    await composer.blur()
    await toggle.tap()
    await expect(page.getByRole('navigation', { name: 'Primary navigation' })).toBeFocused()
    await toggle.tap()
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')
    // Wait for the sentinel to settle, not just the immediate visual close.
    await expect.poll(() => page.evaluate(() => history.state?.kind)).not.toBe('drawer')
    await expect(composer).not.toBeFocused()
    await expectComposerValue(composer, 'Keep this draft without opening its keyboard')
  })

  test('choosing another destination never restores the suspended old composer', async ({ page }) => {
    await setup(page)
    const composer = page.locator('[data-chat-surface="painted"] .chat__editor-content')
    await composer.fill('This stays in the original chat')
    await page.getByRole('button', { name: 'Toggle navigation' }).tap()
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await expect(navigation).toBeFocused()
    await navigation.getByRole('button', { name: NAV_CHATS[1].title, exact: true }).tap()
    await expect(page.locator('[data-chat-surface="painted"]')).toHaveAttribute('data-chat-id', NAV_CHATS[1].id)
    const destination = page.locator('[data-chat-surface="painted"] .chat__editor-content')
    await expect(destination).not.toBeFocused()
    await expectComposerValue(destination, '')
    // Suspend the destination's open keyboard, then leave chat entirely.
    await destination.focus()
    await page.getByRole('button', { name: 'Toggle navigation' }).tap()
    await expect(navigation).toBeFocused()
    await expect(destination).not.toBeFocused()
    await navigateToSettings(page)
    await expect.poll(() => page.evaluate(() => history.state?.kind)).not.toBe('drawer')
    // Settings unpaints the chat, so no `painted` surface remains to query.
    // Neither a retained chat composer nor the keyboard handoff may take focus.
    await expect(page.locator('.chat__editor-content:focus')).toHaveCount(0)
    await expect(page.getByRole('textbox', { name: 'Preparing message input' })).not.toBeFocused()
  })

  test('chat selection closes the drawer before the destination paints', async ({ page }) => {
    let releaseChatDetail
    const wait = new Promise(resolve => { releaseChatDetail = resolve })
    await setup(page, { width: 412, height: 915 }, {
      chatDetailGate: { id: NAV_CHATS[1].id, wait },
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await navigation.getByRole('button', { name: NAV_CHATS[1].title, exact: true }).click()

    const drawer = page.locator('#navigation-drawer')
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(NAV_CHATS[1].id)
    await expect(drawer).not.toHaveClass(/drawer--open/)
    await expect(drawer).not.toHaveClass(/drawer--locked/)
    await expect(page.locator('.shell__content')).not.toHaveAttribute('aria-hidden', 'true')
    await expect.poll(() => page.evaluate(() => ({
      held: document.querySelector('.shell__chat-view--held')?.dataset.chatId,
      staging: document.querySelector('.shell__chat-view--staging')?.dataset.chatId,
    }))).toEqual({
      held: NAV_CHATS[0].id,
      staging: NAV_CHATS[1].id,
    })

    releaseChatDetail()

    await expect(page.locator('[data-chat-surface="painted"]'))
      .toHaveAttribute('data-chat-id', NAV_CHATS[1].id)
    await expect(drawer).not.toHaveClass(/drawer--open/)
    await expect(drawer).not.toHaveClass(/drawer--locked/)
  })

  // The visible chat is the owner's own blank, already created ('materialized')
  // and untouched. New chat only refocuses it, whether or not the drawer list
  // has loaded: before it has, the list cannot vouch for the row, but the
  // open intent does. A create here would be refused (500) and show an error.
  for (const listState of ['loaded', 'still loading']) {
    test(`New chat keeps the visible blank and its complete draft (list ${listState})`, async ({ page }) => {
      const blank = {
        ...NAV_CHATS[0],
        id: '10000000-0000-4000-8000-000000000098',
        title: 'Visible blank',
        has_messages: false,
      }
      await page.addInitScript(chatId => {
        sessionStorage.setItem('new-chat-intent', JSON.stringify({
          chatId,
          status: 'materialized',
        }))
        sessionStorage.setItem(`draft:${chatId}`, JSON.stringify({
          type: 'mobius-composer-draft',
          version: 2,
          updated_at: Date.now(),
          input: 'Keep this unfinished thought',
          attachments: [{
            name: 'reference.txt', size: 12, mime_type: 'text/plain',
          }],
        }))
      }, blank.id)
      const holdList = listState === 'still loading'
      let releaseList
      const listReleased = new Promise(resolve => { releaseList = resolve })
      let listServed = false
      await setup(page, undefined, {
        chats: [blank],
        detailForChat: emptyChatDetail,
        chatListResponder: async route => {
          if (holdList) await listReleased
          listServed = true
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify([blank]),
          }).catch(() => {})
        },
      })

      const painted = page.locator('[data-chat-surface="painted"]')
      const composer = painted.getByRole('textbox', { name: 'Message Möbius…' })
      await expectComposerValue(composer, 'Keep this unfinished thought')
      await expect(painted.getByRole('button', { name: 'Remove reference.txt' })).toBeVisible()

      let createRequests = 0
      await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
        if (route.request().method() !== 'POST') return route.fallback()
        createRequests += 1
        return route.fulfill({ status: 500, body: '{}' })
      })
      await openDrawer(page)
      const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
      await expect(navigation).toBeFocused()
      // The Chats list leaves an untouched blank out, so a loaded list shows as empty.
      await expect(navigation.getByText(holdList ? 'Loading chats…' : 'Nothing recent yet'))
        .toBeVisible()
      await navigation.getByRole('button', { name: 'New chat', exact: true }).click()

      await expect(page.getByRole('button', { name: 'Toggle navigation' }))
        .toHaveAttribute('aria-expanded', 'false')
      await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
        .toBe(blank.id)
      await expect(composer).toBeFocused()
      await expectComposerValue(composer, 'Keep this unfinished thought')
      await expect(painted.getByRole('button', { name: 'Remove reference.txt' })).toBeVisible()
      expect(createRequests).toBe(0)
      expect(await page.evaluate(() => JSON.parse(sessionStorage.getItem('new-chat-intent'))))
        .toEqual({ chatId: blank.id, status: 'materialized' })
      await expect(painted.getByText('Couldn’t start a new chat', { exact: false })).toHaveCount(0)
      expect(listServed).toBe(!holdList)
      releaseList()
    })
  }

  test('a saved New Chat draft outranks a different visible blank', async ({ page }) => {
    const blank = {
      ...NAV_CHATS[0],
      id: '10000000-0000-4000-8000-000000000094',
      title: 'Different blank',
      has_messages: false,
    }
    const intentId = '10000000-0000-4000-8000-000000000095'
    await page.addInitScript(({ chatId, input }) => {
      sessionStorage.setItem('new-chat-intent', JSON.stringify({
        chatId,
        status: 'failed',
      }))
      sessionStorage.setItem(`draft:${chatId}`, JSON.stringify({
        type: 'mobius-composer-draft',
        version: 2,
        updated_at: Date.now(),
        input,
        attachments: [],
      }))
    }, { chatId: intentId, input: 'Resume this saved thought' })
    await setup(page, undefined, {
      chats: [blank],
      detailForChat: emptyChatDetail,
    })

    let releaseCreation
    const creationGate = new Promise(resolve => { releaseCreation = resolve })
    let requestedId = null
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      requestedId = route.request().postDataJSON().id
      await creationGate
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(requestedId)),
      })
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await expect(navigation).toBeFocused()
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()

    const presentation = newChatSurface(page, intentId)
    const composer = presentation.getByRole('textbox', { name: 'Message Möbius…' })
    await expect.poll(() => requestedId).toBe(intentId)
    await expect(composer).toBeFocused()
    await expectComposerValue(composer, 'Resume this saved thought')
    // The saved intent id owns the workspace destination from the first commit,
    // so the different visible blank is never adopted: the active chat is the
    // saved intent, not blank.id.
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(intentId)
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .not.toBe(blank.id)

    releaseCreation()
    const paintedComposer = presentation.locator('.chat__editor-content')
    await expect(paintedComposer).toBeFocused()
    await expectComposerValue(paintedComposer, 'Resume this saved thought')
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(intentId)
  })

  test('an IndexedDB-only New Chat draft keeps its intent id and hydrates', async ({ page }) => {
    const intentId = '10000000-0000-4000-8000-000000000096'
    const durableInput = 'Recovered from the independent durable draft'
    await seedDurableNewChatDraft(page, {
      chatId: intentId,
      input: durableInput,
    })
    await setup(page, undefined, { detailForChat: emptyChatDetail })

    await expect.poll(() => page.evaluate(id => new Promise((resolve, reject) => {
      const request = indexedDB.open('mobius-owner-drafts', 1)
      request.onerror = () => reject(request.error)
      request.onsuccess = () => {
        const transaction = request.result.transaction('drafts-v1', 'readonly')
        const read = transaction.objectStore('drafts-v1').get(id)
        read.onsuccess = () => resolve(read.result || null)
        read.onerror = () => reject(read.error)
      }
    }), intentId)).toContain(durableInput)
    await expect.poll(() => page.evaluate(id => (
      sessionStorage.getItem(`draft:${id}`)
    ), intentId)).toBeNull()
    let releaseCreation
    const creationGate = new Promise(resolve => { releaseCreation = resolve })
    let requestedId = null
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      requestedId = route.request().postDataJSON().id
      await creationGate
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(requestedId)),
      })
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()
    const presentation = newChatSurface(page, intentId)
    const composer = presentation.getByRole('textbox', { name: 'Message Möbius…' })
    await expect.poll(() => requestedId).toBe(intentId)
    await expect(composer).toBeFocused()
    await expectComposerValue(composer, durableInput)
    // Hydration fills the canonical composer's normal session cache. The
    // earlier null assertion proves the input came from IndexedDB only.
    await expect.poll(() => page.evaluate(id => (
      JSON.parse(sessionStorage.getItem(`draft:${id}`))?.input
    ), intentId)).toBe(durableInput)

    releaseCreation()
    const painted = page.locator(
      `[data-chat-surface="painted"][data-chat-id="${intentId}"] .chat__editor-content`,
    )
    await expect(painted).toBeFocused()
    await expectComposerValue(painted, durableInput)
  })

  test('an IDB-only draft survives authoritative intent-id rotation', async ({ page }) => {
    const intentId = '10000000-0000-4000-8000-000000000097'
    const durableInput = 'Carry this durable thought across the conflict'
    await seedDurableNewChatDraft(page, {
      chatId: intentId,
      input: durableInput,
    })
    await setup(page, undefined, { detailForChat: emptyChatDetail })

    let replacementId = null
    let releaseReplacement
    const replacementGate = new Promise(resolve => { releaseReplacement = resolve })
    const requestedIds = []
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      const id = route.request().postDataJSON().id
      requestedIds.push(id)
      if (id === intentId) {
        return route.fulfill({
          status: 409,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Chat id is no longer available' }),
        })
      }
      replacementId = id
      await replacementGate
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(id)),
      })
    })

    const startChatId = await newChatSurface(page).getAttribute('data-chat-id')
    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()
    await expect.poll(() => requestedIds.length).toBe(2)
    expect(requestedIds[0]).toBe(intentId)
    expect(replacementId).not.toBe(intentId)
    expect(replacementId).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    )

    // The authoritative 409 rotates the id: the same canonical surface is now
    // mounted under replacementId (the old intentId surface must be gone).
    const presentation = newChatSurface(page, replacementId)
    await expect(presentation).toBeVisible()
    await expect(newChatSurface(page, intentId)).toHaveCount(0)
    const composer = presentation.getByRole('textbox', { name: 'Message Möbius…' })
    await expect(composer).toBeFocused()
    await expectComposerValue(composer, durableInput)
    await expect.poll(() => page.evaluate(id => ({
      intent: JSON.parse(sessionStorage.getItem('new-chat-intent')),
      replacementDraft: JSON.parse(sessionStorage.getItem(`draft:${id}`))?.input,
    }), replacementId)).toEqual({
      intent: { chatId: replacementId, status: 'allocating' },
      replacementDraft: durableInput,
    })

    releaseReplacement()
    const painted = page.locator(
      `[data-chat-surface="painted"][data-chat-id="${replacementId}"] .chat__editor-content`,
    )
    await expect(painted).toBeFocused()
    await expectComposerValue(painted, durableInput)

    // New Chat recorded its Back target under the minted id before the 409
    // rotated it. History must follow the replacement: Back returns to the chat
    // the tap left, and Forward restores the replacement, never the unavailable id.
    await goBack(page)
    await expect(newChatSurface(page, startChatId)).toBeVisible()
    await goForward(page)
    await expect(newChatSurface(page, replacementId)).toBeVisible()
    await expect(newChatSurface(page, intentId)).toHaveCount(0)
  })

  // Only the mobile drawer carries a history sentinel. The persistent desktop
  // sidebar and the New Chat shortcut have none, but they are the same user
  // navigation and owe Back the same target.
  for (const [source, startNewChat] of [
    ['the desktop sidebar', async (page) => {
      await openDrawer(page)
      await page.getByRole('navigation', { name: 'Primary navigation' })
        .getByRole('button', { name: 'New chat', exact: true }).click()
    }],
    ['the New Chat shortcut', async (page) => {
      await page.keyboard.press('ControlOrMeta+n')
    }],
  ]) {
    test(`New Chat from ${source} leaves Back a target`, async ({ page }) => {
      await setup(page, { width: 1280, height: 900 }, { detailForChat: emptyChatDetail })
      let requestedId = null
      await page.route(/\/api\/chats(?:\?.*)?$/, route => {
        if (route.request().method() !== 'POST') return route.fallback()
        requestedId = route.request().postDataJSON().id
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(createdChat(requestedId)),
        })
      })

      const startChatId = await newChatSurface(page).getAttribute('data-chat-id')
      expect(startChatId).toBeTruthy()
      await startNewChat(page)
      await expect.poll(() => requestedId).not.toBeNull()
      await expect(newChatSurface(page, requestedId)).toBeVisible()

      await goBack(page)
      await expect(newChatSurface(page, startChatId)).toBeVisible()
      await goForward(page)
      await expect(newChatSurface(page, requestedId)).toBeVisible()
    })
  }

  for (const outcome of ['success', 'error']) {
    for (const settleWhileAway of [false, true]) {
      test(`unfinished New Chat survives shortcut Back/Forward (${outcome}, away=${settleWhileAway})`, async ({ page }) => {
        await setup(page, { width: 1280, height: 900 })
        const originalId = await newChatSurface(page).getAttribute('data-chat-id')
        await newChatSurface(page).getByRole('textbox', { name: 'Message Möbius…', exact: true })
          .fill('Draft belonging only to the original chat')
        let releaseCreation
        const gate = new Promise(resolve => { releaseCreation = resolve })
        const requestedIds = []
        let committed = false
        let prematureReads = 0
        await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
          if (route.request().method() !== 'POST') return route.fallback()
          const id = route.request().postDataJSON().id
          requestedIds.push(id)
          if (requestedIds.length === 1) await gate
          if (outcome === 'error' && requestedIds.length === 1) {
            return route.fulfill({ status: 503, json: { detail: 'Temporary failure' } })
          }
          committed = true
          return route.fulfill({ status: 200, json: createdChat(id) })
        })
        await page.route(/\/api\/chats\/([0-9a-f-]+)(?:\?.*)?$/, route => {
          const id = new URL(route.request().url()).pathname.split('/').pop()
          if (route.request().method() !== 'GET' || id !== requestedIds[0]) return route.fallback()
          if (!committed) prematureReads += 1
          return route.fulfill({
            status: committed ? 200 : 404,
            json: committed ? emptyChatDetail() : { detail: 'Chat not found.' },
          })
        })
        await page.keyboard.press('ControlOrMeta+n')
        await expect.poll(() => requestedIds.length).toBe(1)
        const id = requestedIds[0]
        const draft = 'This draft belongs to the unfinished chat'
        const composer = () => newChatSurface(page, id)
          .getByRole('textbox', { name: 'Message Möbius…', exact: true })
        await expectComposerValue(composer(), '')
        await composer().fill(draft)
        await page.keyboard.press('ControlOrMeta+,')
        await expect(newChatSurface(page, originalId)).toBeVisible()
        await expectComposerValue(newChatSurface(page, originalId)
          .getByRole('textbox', { name: 'Message Möbius…', exact: true }),
          'Draft belonging only to the original chat')
        if (settleWhileAway) {
          releaseCreation()
          await expect.poll(() => page.evaluate(() =>
            JSON.parse(sessionStorage.getItem('new-chat-intent'))?.status,
          )).toBe(outcome === 'success' ? 'materialized' : 'failed')
          await expect(newChatSurface(page, originalId)).toBeVisible()
        }
        await page.keyboard.press('ControlOrMeta+.')
        await expect(composer()).toBeVisible()
        await expectComposerValue(composer(), draft)
        expect(prematureReads).toBe(0)
        if (!settleWhileAway) releaseCreation()
        if (outcome === 'error') {
          await expect(page.getByText('Couldn’t start a new chat — your draft is safe.')).toBeVisible()
          // The sidebar offers its own Retry when its list has not loaded.
          await page.locator('#main-content')
            .getByRole('button', { name: 'Retry', exact: true }).click()
          await expect.poll(() => requestedIds.length).toBe(2)
          expect(requestedIds).toEqual([id, id])
        }
        await expect.poll(() => page.evaluate(() =>
          JSON.parse(sessionStorage.getItem('new-chat-intent'))?.status,
        )).toBe('materialized')
        await expectComposerValue(composer(), draft)
        // A second round trip proves neither a late result nor the cleanup
        // replaced this entry with another empty chat.
        await page.keyboard.press('ControlOrMeta+,')
        await expect(newChatSurface(page, originalId)).toBeVisible()
        await page.keyboard.press('ControlOrMeta+.')
        await expectComposerValue(composer(), draft)
        expect(requestedIds.length).toBe(outcome === 'success' ? 1 : 2)
        expect(prematureReads).toBe(0)
      })
    }
  }

  test('a queued first Send survives Back and resumes once after creation on Forward', async ({ page }) => {
    await setup(page, { width: 1280, height: 900 })
    let releaseCreation
    const gate = new Promise(resolve => { releaseCreation = resolve })
    let id
    let created = false
    const sends = []
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      id = route.request().postDataJSON().id
      await gate
      created = true
      return route.fulfill({ status: 200, json: createdChat(id) })
    })
    await page.route(/\/api\/chats\/[0-9a-f-]+\/messages$/, route => {
      sends.push({ created, body: route.request().postDataJSON() })
      // Fail locally rather than inventing a server lifecycle. The assertion
      // is exactly one delivery attempt, not an actual provider invocation.
      return route.fulfill({ status: 503, json: { detail: 'Test delivery failure' } })
    })
    await page.keyboard.press('ControlOrMeta+n')
    await expect.poll(() => id).toBeTruthy()
    const surface = newChatSurface(page, id)
    await surface.getByRole('textbox', { name: 'Message Möbius…', exact: true })
      .fill('Send only in my new chat')
    await surface.getByRole('button', { name: 'Send', exact: true }).click()
    await expect(page.getByText('Queued — starting this chat…')).toBeVisible()
    await page.keyboard.press('ControlOrMeta+,')
    await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
    // Returning BEFORE allocation must not consume the durable send either.
    await page.keyboard.press('ControlOrMeta+.')
    await expect(surface).toBeVisible()
    expect(sends).toEqual([])
    await page.keyboard.press('ControlOrMeta+,')
    await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
    releaseCreation()
    await expect.poll(() => page.evaluate(() =>
      JSON.parse(sessionStorage.getItem('new-chat-intent'))?.status,
    )).toBe('materialized')
    expect(sends).toEqual([])
    await page.keyboard.press('ControlOrMeta+.')
    await expect.poll(() => sends.length).toBe(1)
    expect(sends[0].created).toBe(true)
    await page.keyboard.press('ControlOrMeta+,')
    await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
    await page.keyboard.press('ControlOrMeta+.')
    await expect(surface).toBeVisible()
    expect(sends.length).toBe(1)
  })

  test('a creation conflict while away rotates silently once its chat is visible again', async ({ page }) => {
    await setup(page, { width: 1280, height: 900 })
    let releaseConflict
    const gate = new Promise(resolve => { releaseConflict = resolve })
    const ids = []
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      const id = route.request().postDataJSON().id
      ids.push(id)
      if (ids.length === 1) await gate
      if (id === ids[0]) return route.fulfill({ status: 409, json: { detail: 'Tombstoned' } })
      return route.fulfill({ status: 200, json: createdChat(id) })
    })
    const intentStatus = () => page.evaluate(() =>
      JSON.parse(sessionStorage.getItem('new-chat-intent'))?.status,
    )
    await page.keyboard.press('ControlOrMeta+n')
    await expect.poll(() => ids.length).toBe(1)
    const draft = 'Keep my draft through the conflict'
    await newChatSurface(page, ids[0]).getByRole('textbox', { name: 'Message Möbius…', exact: true }).fill(draft)
    await page.keyboard.press('ControlOrMeta+,')
    await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
    const conflict = page.waitForResponse(response => (
      response.request().method() === 'POST' && response.status() === 409
    ))
    releaseConflict()
    await conflict
    // The conflict is remembered, not surfaced: the owner stays where they
    // are, no replacement id is spent, and nothing is marked failed.
    await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
    expect(ids.length).toBe(1)
    expect(await intentStatus()).toBe('allocating')
    await page.keyboard.press('ControlOrMeta+.')
    await expect.poll(() => ids.length).toBe(2)
    expect(ids[1]).not.toBe(ids[0])
    await expectComposerValue(newChatSurface(page, ids[1]).getByRole('textbox', { name: 'Message Möbius…', exact: true }), draft)
    await expect(page.locator('#main-content')
      .getByRole('button', { name: 'Retry', exact: true })).toHaveCount(0)
    await expect.poll(intentStatus).not.toBe('failed')
    expect(ids.length).toBe(2)
  })

  for (const navigationApi of [true, false]) {
    test(`history shortcuts retain both directions after reload (Navigation API=${navigationApi})`, async ({ page }) => {
      if (!navigationApi) await page.addInitScript(() => {
        Object.defineProperty(window, 'navigation', { value: undefined, configurable: true })
      })
      await setup(page, { width: 1280, height: 900 })
      await openDrawer(page)
      await navigateToChat(page, 1)
      await page.keyboard.press('ControlOrMeta+,')
      await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
      await page.reload({ waitUntil: 'domcontentloaded' })
      await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
      await page.keyboard.press('ControlOrMeta+.')
      await expect(newChatSurface(page, NAV_CHATS[1].id)).toBeVisible()
      await page.reload({ waitUntil: 'domcontentloaded' })
      await expect(newChatSurface(page, NAV_CHATS[1].id)).toBeVisible()
      await page.keyboard.press('ControlOrMeta+,')
      await expect(newChatSurface(page, NAV_CHATS[0].id)).toBeVisible()
      await page.keyboard.press('ControlOrMeta+.')
      await expect(newChatSurface(page, NAV_CHATS[1].id)).toBeVisible()
      await page.keyboard.press('ControlOrMeta+,')
      await openDrawer(page)
      await navigateToChat(page, 2)
      await page.keyboard.press('ControlOrMeta+.')
      await expect(newChatSurface(page, NAV_CHATS[2].id)).toBeVisible()
    })
  }

  test('a fast allocation waits for its IDB-only draft before handoff', async ({ page }) => {
    const intentId = '10000000-0000-4000-8000-000000000098'
    const durableInput = 'Hydrate this before the fast destination takes focus'
    await seedDurableNewChatDraft(page, {
      chatId: intentId,
      input: durableInput,
    })
    await setup(page, undefined, { detailForChat: emptyChatDetail })

    let requestedId = null
    await page.route(/\/api\/chats(?:\?.*)?$/, route => {
      if (route.request().method() !== 'POST') return route.fallback()
      requestedId = route.request().postDataJSON().id
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(requestedId)),
      })
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()
    await expect.poll(() => requestedId).toBe(intentId)
    const painted = page.locator(
      `[data-chat-surface="painted"][data-chat-id="${intentId}"] .chat__editor-content`,
    )
    await expect(painted).toBeFocused()
    await expectComposerValue(painted, durableInput)
  })

  test('New Chat keeps a queued old-chat focus inert through allocation', async ({ page }) => {
    const oldId = NAV_CHATS[0].id
    await setup(page, { width: 1280, height: 900 }, {
      detailForChat: emptyChatDetail,
    })

    let releaseCreation
    const creationGate = new Promise(resolve => { releaseCreation = resolve })
    let requestedId = null
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      requestedId = route.request().postDataJSON().id
      await creationGate
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(requestedId)),
      })
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()
    const presentation = newChatSurface(page)
    const composer = presentation.getByRole('textbox', { name: 'Message Möbius…' })
    await expect.poll(() => requestedId).not.toBeNull()
    await expect(composer).toBeFocused()

    // The old chat may already be parked rather than held after first paint;
    // neither state may accept a late focus callback.
    const coveredOldChat = page.locator(`.shell__chat-view[data-chat-id="${oldId}"]`)
    await expect(coveredOldChat).toHaveAttribute('aria-hidden', 'true')
    // Model a focus callback that was queued by the outgoing ChatView before
    // the presentation committed. The browser must reject it, since the covered
    // chat's contents are skipped, even if the callback itself has escaped
    // React's request cleanup.
    await coveredOldChat.locator('.chat__editor-content')
      .evaluate(textarea => textarea.focus({ preventScroll: true }))
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => (
      requestAnimationFrame(() => requestAnimationFrame(resolve))
    ))))
    await expect(composer).toBeFocused()
    await composer.fill('The cover owns this draft')

    releaseCreation()
    const painted = page.locator(
      `[data-chat-surface="painted"][data-chat-id="${requestedId}"] .chat__editor-content`,
    )
    await expect(painted).toBeFocused()
    await expectComposerValue(painted, 'The cover owns this draft')
  })

  test('late New Chat allocation cannot steal navigation focus or lose the draft', async ({ page }) => {
    await setup(page, undefined, { detailForChat: emptyChatDetail })
    let releaseCreation
    const creationGate = new Promise(resolve => { releaseCreation = resolve })
    let requestedId = null
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      requestedId = route.request().postDataJSON().id
      await creationGate
      return route.fulfill({ status: 200, json: createdChat(requestedId) })
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await expect(navigation).toBeFocused()
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()
    await expect.poll(() => requestedId).not.toBeNull()
    const composer = newChatSurface(page, requestedId)
      .getByRole('textbox', { name: 'Message Möbius…' })
    await expect(composer).toBeFocused()
    await composer.fill('Navigation can recover this')
    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')

    await openDrawer(page)
    await expect(navigation).toBeFocused()
    releaseCreation()
    await expect.poll(() => page.evaluate(() => (
      JSON.parse(sessionStorage.getItem('new-chat-intent'))?.status
    ))).toBe('materialized')
    await expect(navigation).toBeFocused()
    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'true')

    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()
    const resumed = newChatSurface(page, requestedId)
      .getByRole('textbox', { name: 'Message Möbius…' })
    await expect(resumed).toBeFocused()
    await expectComposerValue(resumed, 'Navigation can recover this')
  })

  for (const mode of ['single', 'panes']) {
    test(`a list refresh before New chat's row exists keeps its composer and draft (${mode})`, async ({ page }) => {
      // New Chat routes to its client id before the server row exists. A list
      // refresh in that window once ran the deletion probe, read the pending
      // row's 404 as deletion, closed the composer mid-typing, and let the
      // empty-slot repair create a second, empty chat.
      if (mode === 'panes') {
        const ws = paneModel.setViewMode(
          paneModel.seedFromFlatTabs([{ kind: 'chat', id: NAV_CHATS[0].id }]),
          'panes',
        )
        await seedWorkspace(page, ws)
      }
      await setup(page, { width: 1512, height: 911 }, { detailForChat: emptyChatDetail })
      let releaseCreation
      const creationGate = new Promise(resolve => { releaseCreation = resolve })
      let requestedId = null
      let created = false
      const creates = []
      const readsBeforeCreate = []
      await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
        if (route.request().method() !== 'POST') return route.fallback()
        const body = route.request().postDataJSON()
        creates.push(body.id ?? null)
        if (!body.id) {
          return route.fulfill({ status: 200, json: createdChat('00000000-0000-4000-8000-00000000abcd') })
        }
        requestedId = body.id
        await creationGate
        created = true
        return route.fulfill({ status: 200, json: createdChat(requestedId) })
      })
      // Like the server: the id does not exist until its create commits.
      await page.route(/\/api\/chats\/([0-9a-f-]+)(?:\?.*)?$/, route => {
        const id = new URL(route.request().url()).pathname.split('/').pop()
        if (route.request().method() !== 'GET' || id !== requestedId || created) {
          return route.fallback()
        }
        readsBeforeCreate.push(id)
        return route.fulfill({ status: 404, json: { detail: 'Chat not found' } })
      })

      await openDrawer(page)
      await page.getByRole('navigation', { name: 'Primary navigation' })
        .getByRole('button', { name: 'New chat', exact: true }).click()
      await expect.poll(() => requestedId).not.toBeNull()
      const composer = newChatSurface(page, requestedId)
        .getByRole('textbox', { name: 'Message Möbius…' })
      await composer.fill('Typed before the row exists')
      await page.evaluate(id => {
        window.__newChatSurfaceLost = false
        const selector = `[data-chat-surface="painted"][data-chat-id="${id}"]`
        new MutationObserver(() => {
          if (!document.querySelector(selector)) window.__newChatSurfaceLost = true
        }).observe(document.body, { childList: true, subtree: true, attributes: true })
      }, requestedId)

      // A return after a long absence reconnects the system stream, which
      // re-reads the chat list while the create is still held. Back-date the
      // hide past the quick-wake window (SYSTEM_QUICK_WAKE_MS, 10s) rather than
      // waiting it out.
      const listRefresh = page.waitForResponse(response => (
        response.request().method() === 'GET'
        && /\/api\/chats(?:\?.*)?$/.test(response.url())
      ))
      await page.evaluate(() => {
        const realNow = Date.now
        Date.now = () => realNow() - 11_000
        Object.defineProperty(document, 'visibilityState', { value: 'hidden', configurable: true })
        document.dispatchEvent(new Event('visibilitychange'))
        Date.now = realNow
        Object.defineProperty(document, 'visibilityState', { value: 'visible', configurable: true })
        document.dispatchEvent(new Event('visibilitychange'))
      })
      await listRefresh
      await page.evaluate(() => new Promise(resolve => (
        requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(resolve, 250)))
      )))
      expect(await page.evaluate(() => window.__newChatSurfaceLost)).toBe(false)

      releaseCreation()
      await expect.poll(() => page.evaluate(() => (
        JSON.parse(sessionStorage.getItem('new-chat-intent'))?.status
      ))).toBe('materialized')
      await expectComposerValue(composer, 'Typed before the row exists')
      expect(await page.evaluate(() => window.__newChatSurfaceLost)).toBe(false)
      expect(creates).toEqual([requestedId])
      expect(readsBeforeCreate).toEqual([])
    })
  }

  test('New chat does not reuse a blank hidden behind Settings', async ({ page }) => {
    const blank = {
      ...NAV_CHATS[0],
      id: '10000000-0000-4000-8000-000000000097',
      title: 'Hidden blank',
      has_messages: false,
    }
    let newChatId = null
    await setup(page, undefined, {
      chats: [blank],
      detailForChat: emptyChatDetail,
    })
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      newChatId = route.request().postDataJSON().id
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(newChatId)),
      })
    })

    await openDrawer(page)
    await navigateToSettings(page)
    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await expect(navigation).toBeFocused()
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()

    await expect(page.locator('.settings')).toHaveCount(0)
    await expect.poll(() => newChatId).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    )
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(newChatId)
    await expect(page.locator('[data-chat-surface="painted"]'))
      .toHaveAttribute('data-chat-id', newChatId)
    await expect(page.locator('[data-chat-surface="painted"] .chat__editor-content')).toBeFocused()
  })

  test('New chat keeps options geometry, phone focus, and early typing through allocation', async ({ page }) => {
    await setup(page)
    await expect.poll(() => page.evaluate(() => (
      matchMedia('(hover: none) and (pointer: coarse)').matches
    ))).toBe(true)

    let releaseCreation
    const creationGate = new Promise(resolve => { releaseCreation = resolve })
    let requestedId = null
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      requestedId = route.request().postDataJSON().id
      await creationGate
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(requestedId)),
      })
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    // Let the drawer's opening focus frame settle before the New-chat tap.
    // The real regression is focus lost after this settled user interaction,
    // not a synthetic test click racing the drawer's own opening frame.
    await expect(navigation).toBeFocused()
    await navigation
      .getByRole('button', { name: 'New chat', exact: true })
      .click()

    const presentation = newChatSurface(page)
    const immediateComposer = presentation.getByRole('textbox', { name: 'Message Möbius…' })
    // Local attachment actions remain available; server reads wait for allocation.
    const pendingOptions = presentation.locator('.composer-plus > button')
    await expect(presentation).toBeVisible()
    await expect(presentation.getByText("What's on your mind?", { exact: true })).toBeVisible()
    await expect(pendingOptions).toHaveCount(1)
    await expect(pendingOptions).toBeVisible()
    await expect(pendingOptions.locator('svg').first()).toBeVisible()
    const pendingOptionsBox = await pendingOptions.boundingBox()
    await expect.poll(() => requestedId).not.toBeNull()
    const prematureReads = []
    const observeRead = request => {
      if (request.url().includes(`/api/chats/${requestedId}/`)) {
        prematureReads.push(new URL(request.url()).pathname)
      }
    }
    page.on('request', observeRead)
    await pendingOptions.click()
    const options = page.getByRole('dialog', { name: 'Chat options', exact: true })
    await expect(options.getByRole('button', { name: /Files or photos/ })).toBeEnabled()
    await pendingOptions.click()
    await expect(options).toHaveCount(0)
    page.off('request', observeRead)
    expect(prematureReads).toEqual([])
    await expect(immediateComposer).toBeFocused()
    await page.keyboard.type('Typed while opening')
    await expect.poll(() => requestedId).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    )
    await expect.poll(() => page.evaluate(id => (
      JSON.parse(sessionStorage.getItem('new-chat-intent'))?.chatId === id
    ), requestedId)).toBe(true)
    await expect.poll(() => page.evaluate(id => (
      JSON.parse(sessionStorage.getItem(`draft:${id}`))?.input
    ), requestedId)).toBe('Typed while opening')

    releaseCreation()

    const composer = page.locator('[data-chat-surface="painted"] .chat__editor-content')
    await expect(composer).toBeFocused()
    await expectComposerValue(composer, 'Typed while opening')
    // Allocation keeps the same canonical composer instead of swapping in a
    // second surface: exactly one message composer exists throughout.
    await expect(page.getByRole('textbox', { name: 'Message Möbius…' })).toHaveCount(1)
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(requestedId)
    await expect.poll(() => page.evaluate(id => (
      JSON.parse(sessionStorage.getItem('new-chat-intent'))
    ), requestedId)).toEqual({ chatId: requestedId, status: 'materialized' })
    await expect.poll(async () => ({
      ...await composerSelection(composer),
      length: (await composerValue(composer)).length,
    })).toEqual({ start: 19, end: 19, length: 19 })
    const readySurface = page.locator('[data-chat-surface="painted"]')
    const readyOptions = readySurface.locator('.composer-plus > button')
    await expect(readyOptions).toHaveCount(1)
    await expect(readyOptions).toBeVisible()
    await expect(readyOptions).toBeEnabled()
    const readyOptionsBox = await readyOptions.boundingBox()
    expect(pendingOptionsBox).not.toBeNull()
    expect(readyOptionsBox).not.toBeNull()
    expect(readyOptionsBox.width).toBe(pendingOptionsBox.width)
    expect(readyOptionsBox.height).toBe(pendingOptionsBox.height)
    expect(Math.abs(readyOptionsBox.x - pendingOptionsBox.x)).toBeLessThanOrEqual(1)
    expect(Math.abs(readyOptionsBox.y - pendingOptionsBox.y)).toBeLessThanOrEqual(1)
    await page.keyboard.type(' after allocation')
    await expectComposerValue(composer, 'Typed while opening after allocation')
  })

  test('failed New chat allocation survives reload and retries the same id', async ({ page }) => {
    await setup(page)
    let createCount = 0
    let requestedId = null
    let created = false
    const createdIds = []
    let releaseRetry
    const retryGate = new Promise(resolve => { releaseRetry = resolve })
    await page.route(/\/api\/chats(?:\?.*)?$/, async route => {
      if (route.request().method() !== 'POST') return route.fallback()
      createCount += 1
      const body = route.request().postDataJSON()
      createdIds.push(body.id ?? null)
      requestedId ||= body.id
      expect(body.id).toBe(requestedId)
      if (createCount === 1) {
        return route.fulfill({
          status: 503,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'temporarily unavailable' }),
        })
      }
      await retryGate
      created = true
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(createdChat(requestedId)),
      })
    })
    // Like the server: the id does not exist until its create commits, and
    // then holds no messages. A chat that holds some is never resumed.
    await page.route(/\/api\/chats\/([0-9a-f-]+)(?:\?.*)?$/, route => {
      const id = new URL(route.request().url()).pathname.split('/').pop()
      if (route.request().method() !== 'GET' || id !== requestedId) return route.fallback()
      return created
        ? route.fulfill({ status: 200, json: emptyChatDetail() })
        : route.fulfill({ status: 404, json: { detail: 'Chat not found' } })
    })

    await openDrawer(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await expect(navigation).toBeFocused()
    await navigation.getByRole('button', { name: 'New chat', exact: true }).click()

    const presentation = newChatSurface(page)
    const composer = presentation.getByRole('textbox', { name: 'Message Möbius…' })
    await expect(presentation).toBeVisible()
    await expect(composer).toBeFocused()
    await composer.fill('Survives retry and reload')
    await expect(page.getByText('Couldn’t start a new chat — your draft is safe.'))
      .toBeVisible()
    await expect(presentation.getByRole('button', { name: 'Retry' })).toBeVisible()
    await expect.poll(() => page.evaluate(id => ({
      intent: JSON.parse(sessionStorage.getItem('new-chat-intent')),
      draft: JSON.parse(sessionStorage.getItem(`draft:${id}`))?.input,
    }), requestedId)).toEqual({
      intent: { chatId: requestedId, status: 'failed' },
      draft: 'Survives retry and reload',
    })

    // The chat was never created, so its 404 is not deletion: the reload keeps
    // it on screen with its text, without taking focus, and asks once more to
    // create the same id.
    await page.reload({ waitUntil: 'domcontentloaded' })
    await page.waitForSelector('.shell', { timeout: 10000 })
    const restored = newChatSurface(page, requestedId)
      .getByRole('textbox', { name: 'Message Möbius…' })
    await expectComposerValue(restored, 'Survives retry and reload')
    await expect.poll(() => createCount).toBe(2)
    await expect(restored).not.toBeFocused()
    await expect.poll(() => page.evaluate(id => ({
      intent: JSON.parse(sessionStorage.getItem('new-chat-intent')),
      draft: JSON.parse(sessionStorage.getItem(`draft:${id}`))?.input,
    }), requestedId)).toEqual({
      intent: { chatId: requestedId, status: 'allocating' },
      draft: 'Survives retry and reload',
    })

    // New chat again resumes that same chat rather than starting another.
    await openDrawer(page)
    const reloadedNavigation = page.getByRole('navigation', { name: 'Primary navigation' })
    await expect(reloadedNavigation).toBeFocused()
    await reloadedNavigation.getByRole('button', { name: 'New chat', exact: true }).click()
    await expect(restored).toBeFocused()
    await expectComposerValue(restored, 'Survives retry and reload')

    releaseRetry()
    const paintedComposer = page.locator('[data-chat-surface="painted"] .chat__editor-content')
    await expect(paintedComposer).toBeFocused()
    await expectComposerValue(paintedComposer, 'Survives retry and reload')
    // The retried allocation resolves into the same canonical surface rather
    // than tearing down and remounting a separate presentation.
    await expect(page.getByRole('textbox', { name: 'Message Möbius…' })).toHaveCount(1)
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(requestedId)
    expect(createdIds).toEqual([requestedId, requestedId])
  })
})

test.describe('Desktop sidebar navigation', () => {
  async function setupDesktop(page, open = true, options = {}) {
    await page.addInitScript(({ key, value }) => {
      if (localStorage.getItem(key) === null) localStorage.setItem(key, value)
    }, {
      key: 'mobius:desktop-sidebar-open:v1',
      value: String(open),
    })
    await setup(page, { width: 1280, height: 800 }, options)
  }

  test('a stale focus refresh cannot make a newly pinned chat disappear', async ({ page }) => {
    let serverChats = NAV_CHATS.map((chat, index) => ({
      ...chat,
      // Keep one existing pin after the server's returned rank but before the
      // client's optimistic clock. The final DOM order therefore proves the
      // mutation response—not the optimistic timestamp—became canonical.
      pinned_at: index === 1 ? '2026-09-12T12:00:30' : null,
    }))
    let listRequests = 0
    // Identify the focus refresh by arming the hold, not by request count:
    // boot may issue one or two (cancelled) list reads.
    let holdArmed = false
    let staleListHeld = false
    let staleListFinished = false
    let releaseStaleList
    let releasePinWrite
    const staleListGate = new Promise(resolve => { releaseStaleList = resolve })
    const pinWriteGate = new Promise(resolve => { releasePinWrite = resolve })

    await setupDesktop(page, true, {
      chats: serverChats,
      chatListResponder: async route => {
        listRequests += 1
        const snapshot = serverChats.map(chat => ({ ...chat }))
        const hold = holdArmed && !staleListHeld
        if (hold) {
          staleListHeld = true
          await staleListGate
        }
        try {
          await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(snapshot),
          })
        } catch {
          // The page may cancel a list read it has superseded; that stale
          // snapshot then never lands, which is the safe outcome here.
        } finally {
          if (hold) staleListFinished = true
        }
      },
      chatPatchResponder: async route => {
        const id = new URL(route.request().url()).pathname.split('/').pop()
        const body = route.request().postDataJSON()
        await pinWriteGate
        serverChats = serverChats.map(chat => (
          chat.id === id
            ? {
                ...chat,
                pinned_at: body.pinned ? '2026-09-12T12:00:00' : null,
              }
            : chat
        ))
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            ok: true,
            pinned_at: body.pinned ? '2026-09-12T12:00:00' : null,
          }),
        })
      },
    })

    // A real return to the tab revalidates chats even inside staleTime. Hold
    // that request at the older unpinned snapshot while the owner pins.
    holdArmed = true
    await page.evaluate(() => window.dispatchEvent(new Event('visibilitychange')))
    // Any drawer read that starts after arming and before the pin commits is
    // a stale read for this case. On a slow runner the focus refresh can
    // coalesce into the next readiness-driven read rather than fire at once.
    await expect.poll(() => staleListHeld, { timeout: 15000 }).toBe(true)

    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    const alpha = navigation.getByRole('button', { name: NAV_CHATS[0].title, exact: true })
    await alpha.focus()
    await page.keyboard.press('Shift+F10')
    await page.getByRole('menuitem', { name: 'Pin', exact: true }).click()

    const pinnedSection = navigation.getByRole('region', { name: 'Pinned' })
    const pinnedAlpha = pinnedSection.locator(`[data-drawer-key="chat:${NAV_CHATS[0].id}"]`)
    await expect(pinnedAlpha).toBeVisible()

    releaseStaleList()
    await expect.poll(() => staleListFinished).toBe(true)
    await page.evaluate(() => new Promise(resolve => (
      requestAnimationFrame(() => requestAnimationFrame(resolve))
    )))
    await expect(pinnedAlpha).toBeVisible()
    const listRequestsBeforeWrite = listRequests

    releasePinWrite()
    await expect(pinnedAlpha).toBeVisible()
    // Committing the pin applies the server rank directly; it must not need
    // another list read to become canonical.
    await expect.poll(() => listRequests).toBe(listRequestsBeforeWrite)
    await expect.poll(() => pinnedSection.locator('[data-pinned-key]').evaluateAll(
      rows => rows.map(row => row.dataset.pinnedKey),
    )).toEqual([
      `chat:${NAV_CHATS[0].id}`,
      `chat:${NAV_CHATS[1].id}`,
    ])
  })

  test('desktop web, tablet and phone render without a document zoom (desktop density is built in)', async ({ page }) => {
    await setupDesktop(page)

    const readDensity = () => page.evaluate(() => {
      const root = document.documentElement
      const rootRect = root.getBoundingClientRect()
      const shellRect = document.querySelector('.shell').getBoundingClientRect()
      return {
        ratio: root.offsetWidth > 0 ? rootRect.width / root.offsetWidth : 0,
        shell: {
          left: shellRect.left,
          top: shellRect.top,
          right: shellRect.right,
          bottom: shellRect.bottom,
        },
        viewport: { width: innerWidth, height: innerHeight },
      }
    })

    for (const { label, size, ratio } of [
      { label: 'desktop boundary', size: { width: 1024, height: 800 }, ratio: 1 },
      { label: 'below desktop', size: { width: 1023, height: 800 }, ratio: 1 },
      { label: 'phone', size: { width: 390, height: 844 }, ratio: 1 },
    ]) {
      await test.step(label, async () => {
        await page.setViewportSize(size)
        await expect.poll(async () => (await readDensity()).ratio).toBeCloseTo(ratio, 2)
        const density = await readDensity()
        expect(density.shell.left).toBeCloseTo(0, 1)
        expect(density.shell.top).toBeCloseTo(0, 1)
        expect(density.shell.right).toBeCloseTo(density.viewport.width, 1)
        expect(density.shell.bottom).toBeCloseTo(density.viewport.height, 1)
      })
    }

    // Desktop density is built in: whole-pixel 0.9 sizes inside the shell.
    await page.setViewportSize({ width: 1024, height: 800 })
    await expect.poll(() => page.evaluate(() => ({
      gated: document.documentElement.classList.contains('mobius-desktop-density'),
      rail: getComputedStyle(document.querySelector('.shell')).getPropertyValue('--desktop-rail-width').trim(),
    }))).toEqual({ gated: true, rail: '52px' })
  })

  test('rename stays focused after the action menu leaves browser history', async ({ page }) => {
    await setupDesktop(page)
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    const alpha = navigation.getByRole('button', { name: NAV_CHATS[0].title, exact: true })

    await alpha.focus()
    await page.keyboard.press('Shift+F10')
    await expect.poll(() => page.evaluate(() => history.state?.kind)).toBe('dismissible')
    await page.getByRole('menuitem', { name: 'Rename', exact: true }).click()

    const editor = navigation.getByRole('textbox', { name: 'Rename chat' })
    await expect.poll(() => page.evaluate(() => history.state?.kind)).not.toBe('dismissible')
    await expect(editor).toBeFocused()
    await expect(editor).toHaveValue(NAV_CHATS[0].title)

    await page.keyboard.press('Escape')
    await expect(alpha).toBeVisible()
  })

  test('28. desktop sidebar reserves workspace width and persists its toggle', async ({ page }) => {
    await setupDesktop(page)

    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    const sidebar = page.getByRole('navigation', { name: 'Primary navigation' })
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await expect(sidebar).toBeVisible()
    await expect(page.locator('.drawer-overlay')).toHaveCount(0)
    await expect(page.locator('.shell__content')).not.toHaveAttribute('aria-hidden', 'true')

    const geometry = await page.evaluate(() => {
      const drawerElement = document.querySelector('#navigation-drawer')
      const drawer = drawerElement.getBoundingClientRect()
      const content = document.querySelector('.shell__content').getBoundingClientRect()
      return {
        drawerRight: drawer.right,
        drawerWidth: drawer.width,
        drawerLayoutWidth: drawerElement.offsetWidth,
        contentLeft: content.left,
      }
    })
    const paintScale = geometry.drawerWidth / geometry.drawerLayoutWidth
    expect(geometry.drawerRight).toBeCloseTo(geometry.drawerLayoutWidth * paintScale, 1)
    expect(geometry.contentLeft).toBe(geometry.drawerRight)

    await toggle.click()
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')
    await expect.poll(() => page.evaluate(() => (
      localStorage.getItem('mobius:desktop-sidebar-open:v1')
    ))).toBe('false')
    await expect.poll(() => page.locator('.shell__content').evaluate(
      element => element.getBoundingClientRect().left,
    // The collapsed rail: 58px written, 52px at the shell's desktop density.
    )).toBeCloseTo(52 * paintScale, 1)

    await page.reload({ waitUntil: 'domcontentloaded' })
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  })

  test('29. desktop destinations keep the sidebar open without no-op history edges', async ({ page }) => {
    await setupDesktop(page)
    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    const alpha = navigation.getByRole('button', { name: 'Navigation Alpha', exact: true })
    const beta = navigation.getByRole('button', { name: 'Navigation Beta', exact: true })

    await expect(alpha).toHaveAttribute('aria-current', 'page')
    await alpha.focus()
    // The ring follows keyboard navigation, so arrive with real keys.
    await page.keyboard.press('Tab')
    await page.keyboard.press('Shift+Tab')
    await expect(alpha).toBeFocused()
    await expect(alpha).toHaveCSS('outline-style', 'solid')
    expect(await alpha.evaluate(element => Number.parseFloat(
      getComputedStyle(element).outlineWidth,
    ))).toBeGreaterThan(0)
    const initialLength = await page.evaluate(() => history.length)
    await alpha.click()
    expect(await page.evaluate(() => history.length)).toBe(initialLength)

    await beta.click()
    await expect(beta).toHaveAttribute('aria-current', 'page')
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
    const afterBeta = await page.evaluate(() => history.length)
    expect(afterBeta).toBe(initialLength + 1)

    await beta.click()
    expect(await page.evaluate(() => history.length)).toBe(afterBeta)

    await page.evaluate(() => history.back())
    await expect(alpha).toHaveAttribute('aria-current', 'page')
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')

    const settings = navigation.getByRole('button', { name: 'Settings', exact: true })
    await settings.click()
    await expect(settings)
      .toHaveAttribute('aria-current', 'page')
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  })

  test('30. widening restores the saved desktop preference, not the mobile modal state', async ({ page }) => {
    await setupDesktop(page, false)
    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')

    await page.setViewportSize({ width: 412, height: 915 })
    await toggle.click()
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await expect(page.locator('.drawer-overlay')).toBeVisible()

    await page.setViewportSize({ width: 1280, height: 800 })
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')
    await expect(page.locator('.drawer-overlay')).toHaveCount(0)
    await expect(page.locator('.shell__content')).not.toHaveAttribute('aria-hidden', 'true')
    await expect.poll(() => page.evaluate(() => history.state?.kind)).not.toBe('drawer')
  })

  test('31. breakpoint cleanup stays modal and seeks through phantom history', async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem('mobius:desktop-sidebar-open:v1', 'true')
    })
    await setup(page)
    const toggle = page.getByRole('button', { name: 'Toggle navigation' })

    await page.evaluate(() => history.pushState(null, ''))
    await toggle.click()
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')

    await page.evaluate(() => {
      const originalBack = history.back.bind(history)
      history.back = () => {
        window.__releaseBreakpointBack = () => {
          history.back = originalBack
          originalBack()
        }
      }
    })
    await page.setViewportSize({ width: 1280, height: 800 })
    await page.waitForFunction(() => typeof window.__releaseBreakpointBack === 'function')

    // Desktop mode is requested, but the still-open mobile sentinel retains its
    // complete modal boundary until the traversal is allowed to finish.
    await expect(page.locator('.drawer-overlay')).toBeVisible()
    await expect(page.locator('.shell__content')).toHaveAttribute('aria-hidden', 'true')

    await page.evaluate(() => window.__releaseBreakpointBack())
    await expect(page.locator('.drawer.drawer--persistent')).toBeVisible()
    await expect(page.locator('.drawer-overlay')).toHaveCount(0)
    await expect(page.locator('.shell__content')).not.toHaveAttribute('aria-hidden', 'true')
    await expect.poll(() => page.evaluate(() => history.state?.__mobiusNav)).toBe(true)

    // Scope to the sidebar landmark: builder mode (the default view-mode) opens
    // Settings as a canonical pane tab, so an unscoped `Settings` role query
    // matches BOTH the sidebar nav item and that tab. This test is about the
    // sidebar item's active highlight.
    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    const settings = navigation.getByRole('button', { name: 'Settings', exact: true })
    await settings.click()
    await expect(settings)
      .toHaveAttribute('aria-current', 'page')
  })
})

test.describe('Drawer touch lifecycle', () => {
  test.use({ hasTouch: true })

  test('an interrupted workspace drag cannot consume the next real drawer-row tap', async ({ page }) => {
    // Touch drawer rows own menu/reorder locally; a hybrid device's mouse or
    // trackpad still uses the row-to-workspace drag contract tested below.
    await setup(page, { width: 412, height: 915 })
    await openDrawer(page)

    // The coordinate-level touchscreen tap below cannot use Playwright's
    // locator click re-targeting. Wait until the 250ms opening transition has
    // stopped moving the row before sampling its bounding box; otherwise a
    // valid tap can land at the row's old in-flight coordinate under load.
    const drawer = page.locator('#navigation-drawer')
    await expect(drawer).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 0, 0)')

    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    const beta = navigation.getByRole('button', { name: NAV_CHATS[1].title, exact: true })
    await expect(beta).toBeVisible()

    // Reproduce the hybrid-device interruption precisely: a trackpad/mouse
    // drawer-row drag enters the workspace controller and installs its
    // transparent viewport layer, then the browser steals the terminal event.
    // Standard phone mode has no tab strip, while touch on drawer rows belongs
    // to their local menu/reorder owner, so this is the real drawer source.
    await beta.evaluate((row) => {
      const box = row.getBoundingClientRect()
      const start = {
        bubbles: true,
        cancelable: true,
        pointerId: 1,
        pointerType: 'mouse',
        isPrimary: true,
        button: 0,
        // A real primary-button drag reports the held button on every event.
        // A move with buttons=0 is a released (or chorded) mouse, which the
        // workspace drag retires before it can arm.
        buttons: 1,
        clientX: box.left + 40,
        clientY: box.top + box.height / 2,
      }
      row.dispatchEvent(new PointerEvent('pointerdown', start))
      window.dispatchEvent(new PointerEvent('pointermove', {
        ...start,
        clientX: start.clientX + 30,
      }))
    })
    await expect(page.locator('.workspace__drag-shield')).toHaveCount(1)
    await expect(page.locator('.workspace__drag-shield')).toHaveCSS('pointer-events', 'none')

    // A real touchscreen gesture (not HTMLElement.click) must both reconcile the
    // abandoned session and activate its row in this SAME interaction. Mobile
    // browsers commonly reuse pointerId=1, which is why identity cannot stand in
    // for the old pointer's liveness.
    const box = await beta.boundingBox()
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)

    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(NAV_CHATS[1].id)
    await expect(page.locator('.workspace__drag-shield')).toHaveCount(0)
  })

  test('touch rows recover through both responsive drawer modes', async ({ page }) => {
    await setup(page, { width: 412, height: 915 })
    await openDrawer(page)

    // Widening consumes the mobile history sentinel before converting the modal
    // into a persistent sidebar. `drawer--locked` is deliberately allowed only
    // during that traversal; it must not survive into the interactive sidebar.
    await page.setViewportSize({ width: 1280, height: 800 })
    const drawer = page.locator('#navigation-drawer')
    await expect(drawer).toHaveClass(/drawer--persistent/)
    await expect(drawer).not.toHaveClass(/drawer--locked/)
    await expect(drawer).toHaveAttribute('aria-hidden', 'false')

    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    const beta = navigation.getByRole('button', { name: NAV_CHATS[1].title, exact: true })
    let box = await beta.boundingBox()
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(NAV_CHATS[1].id)

    // Narrowing returns to a closed modal; one real touch opens it and one real
    // touch selects a different destination. No desktop interaction lock or
    // stale sentinel may leak across the reverse transition.
    await page.setViewportSize({ width: 412, height: 915 })
    await expect(drawer).not.toHaveClass(/drawer--persistent/)
    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    box = await toggle.boundingBox()
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await expect(drawer).toHaveCSS('transform', 'matrix(1, 0, 0, 1, 0, 0)')

    const gamma = navigation.getByRole('button', { name: NAV_CHATS[2].title, exact: true })
    box = await gamma.boundingBox()
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(NAV_CHATS[2].id)
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')
  })

  test('a drawer selection survives its recovered close arriving late', async ({ page }) => {
    await page.route('**/api/client-error', route => route.fulfill({
      status: 204,
      body: '',
    }))
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    // Hold the explicit scrim-close traversal past the stale-close recovery
    // boundary. The shell must let the next real tap reopen the drawer without
    // forgetting that this exact programmatic Back can still arrive later.
    await page.evaluate(() => {
      const originalBack = history.back.bind(history)
      history.back = () => {
        window.__releaseLateDrawerClose = () => {
          history.back = originalBack
          originalBack()
        }
      }
    })
    await closeDrawerButton(page)
    await page.evaluate(() => {
      const originalNow = Date.now.bind(Date)
      Date.now = () => originalNow() + 5000
      window.__restoreDateNow = () => { Date.now = originalNow }
    })

    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    let box = await toggle.boundingBox()
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
    await page.evaluate(() => window.__restoreDateNow())

    const navigation = page.getByRole('navigation', { name: 'Primary navigation' })
    const beta = navigation.getByRole('button', { name: NAV_CHATS[1].title, exact: true })
    await expect(page.locator('#navigation-drawer'))
      .toHaveCSS('transform', 'matrix(1, 0, 0, 1, 0, 0)')
    box = await beta.boundingBox()
    await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(NAV_CHATS[1].id)
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')

    await page.evaluate(() => window.__releaseLateDrawerClose())
    await expect.poll(() => page.evaluate(() => history.state?.route?.chatId))
      .toBe(NAV_CHATS[1].id)
    await expect.poll(() => page.evaluate(() => localStorage.getItem('moebius_active_chat')))
      .toBe(NAV_CHATS[1].id)

    const trace = await page.evaluate(() => {
      const ring = JSON.parse(sessionStorage.getItem('mobius:error-log') || '[]')
      return ring.find(entry => entry.where === 'useNavigation.recoveredDrawerClose')
    })
    expect(trace).toBeTruthy()
    expect(JSON.parse(trace.stack)).toEqual({
      sourceKind: 'nav',
      destinationKind: 'base',
      sourceIndex: 1,
      destinationIndex: 0,
      expectedReturn: true,
      selectionChanged: true,
    })
    const serializedTrace = JSON.stringify(trace)
    for (const { id, title } of NAV_CHATS) {
      expect(serializedTrace).not.toContain(id)
      expect(serializedTrace).not.toContain(title)
    }
  })
})

test.describe('Back button edge cases', () => {
  test('5. Multiple navigations — back pops in LIFO order', async ({ page }) => {
    await setup(page)

    // Navigate: chat A -> open drawer -> chat B -> open drawer -> chat C.
    await openDrawer(page)
    await navigateToChat(page, 0)
    const chatA = (await getNavState(page)).activeChatId

    await openDrawer(page)
    await navigateToChat(page, 1)
    const chatB = (await getNavState(page)).activeChatId

    if (chatA && chatB && chatA !== chatB) {
      // Back should return to chat A.
      await goBack(page)
      const afterBack = await getNavState(page)
      expect(afterBack.activeChatId).toBe(chatA)
    }
  })

  test('6. URL stays at /shell/ throughout navigation', async ({ page }) => {
    await setup(page)
    expect((await getNavState(page)).url).toBe('/shell/')

    await openDrawer(page)
    // Move to a different chat so this test creates a real navigation entry. Opening
    // and selecting the already-active row only consumes the drawer sentinel; a
    // subsequent Back would correctly leave the app because there is no chat route
    // to return to.
    await navigateToChat(page, 1)
    expect((await getNavState(page)).url).toBe('/shell/')

    await goBack(page)
    expect((await getNavState(page)).url).toBe('/shell/')
  })

  test('8. Drawer cycles return to the same view + closed state', async ({ page }) => {
    // The UX-relevant invariant is "after N drawer cycles you are
    // still on the same view with drawer closed." history.length may
    // stay elevated due to Navigation API intercept() semantics, but
    // exit-on-back from the bottom of the stack still works because
    // the active history index returns to baseline after each close.
    await setup(page)
    const start = await getNavState(page)

    for (let i = 0; i < 5; i++) {
      await openDrawer(page)
      await closeDrawerButton(page)
    }
    const end = await getNavState(page)
    expect(end.drawerOpen).toBe(false)
    expect(end.activeChatId).toBe(start.activeChatId)
    expect(end.hasChat).toBe(true)
  })

  test('9. Drawer close (toggle) on a non-default view stays on that view', async ({ page }) => {
    // Regression guard for the bug where closeDrawer's history.back()
    // was popping the navStack and yanking the user out of the current
    // view. Sequence: navigate to settings, open drawer, close it via
    // the brand toggle — must stay on settings, not pop back to chat.
    await setup(page)

    // Move to a non-default view (settings) so navStack is non-empty.
    await openDrawer(page)
    await navigateToSettings(page)
    const onSettings = await page.evaluate(
      () => !!document.querySelector('.settings')
    )
    expect(onSettings).toBe(true)

    // Open drawer (sentinel + drawer open) and close via the brand toggle.
    await openDrawer(page)
    expect((await getNavState(page)).drawerOpen).toBe(true)

    await closeDrawerButton(page)
    const stillOnSettings = await page.evaluate(
      () => !!document.querySelector('.settings')
    )
    const afterClose = await getNavState(page)
    expect(afterClose.drawerOpen).toBe(false)
    expect(stillOnSettings).toBe(true)
  })

  test('10. Back from drawer-open closes drawer and stays on view (drawer-first)', async ({ page }) => {
    // Drawer-first contract: a back-gesture while the drawer is open
    // closes the drawer ONLY — does not pop navStack, does not
    // navigate. This was the regression at the heart of the
    // "tapping outside drawer scrolls and goes back" bug. handleBack
    // checks `drawerOpenRef && drawerPushedRef` and returns early
    // after closing drawer state.
    //
    // Sequence: chat -> drawer-open + nav-to-settings -> drawer-open
    // again -> back. Result: drawer closed, STAYS on settings.
    await setup(page)

    await openDrawer(page)
    await navigateToSettings(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)

    await openDrawer(page)
    expect((await getNavState(page)).drawerOpen).toBe(true)

    await goBack(page)

    const afterBack = await getNavState(page)
    expect(afterBack.drawerOpen).toBe(false)
    // KEY: still on settings (drawer-first didn't pop navStack).
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)
  })
})

test.describe('Drawer state machine — extended invariants', () => {
  // These tests pin down each transition of the navigation/drawer state
  // machine. A modal drawer owns one history sentinel; destination navigation
  // retags that entry, and every close is consumed by the popstate handler.

  test('11. Repeated openDrawer clicks while open are toggle-guarded no-ops', async ({ page }) => {
    // The toggle button calls openDrawer only when aria-expanded is
    // false, so repeated taps after the drawer is already open don't
    // re-fire openDrawer. This locks in the toggle's idempotency
    // (matters because openDrawer pushes a sentinel; double-firing
    // would leak entries and the close-via-back would pop only one).
    await setup(page)
    const before = await page.evaluate(() => history.length)
    for (let i = 0; i < 3; i++) await openDrawer(page)
    const after = await page.evaluate(() => history.length)
    expect(after).toBe(before + 1) // exactly one push, regardless of click count
    expect((await getNavState(page)).drawerOpen).toBe(true)
  })

  test('Brand button is the only header drawer trigger', async ({ page }) => {
    await setup(page)

    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    const header = page.locator('.shell__bar')
    await expect(toggle).toHaveAttribute('type', 'button')
    await expect(toggle).toHaveAttribute('aria-controls', 'navigation-drawer')
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')

    const [toggleBox, headerBox] = await Promise.all([toggle.boundingBox(), header.boundingBox()])
    expect(toggleBox).not.toBeNull()
    expect(headerBox).not.toBeNull()
    expect(toggleBox.width).toBeLessThan(headerBox.width / 2)

    // A tap in the intentionally empty part of the toolbar must not open the drawer.
    await page.mouse.click(headerBox.x + headerBox.width - 12, headerBox.y + headerBox.height / 2)
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')

    await toggle.focus()
    await page.keyboard.press('Space')
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  })

  test('13. Drawer open -> nav-to-settings -> back returns to chat (not drawer)', async ({ page }) => {
    // After navTo, the sentinel is "consumed" semantically — drawerPushedRef
    // is false. Back from settings must pop the navStack, not re-open the
    // drawer.
    await setup(page)
    const startId = (await getNavState(page)).activeChatId

    await openDrawer(page)
    await navigateToSettings(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)

    await goBack(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(false)
    const after = await getNavState(page)
    expect(after.drawerOpen).toBe(false)
    expect(after.activeChatId).toBe(startId)
    expect(after.hasChat).toBe(true)
  })

  test('15. Two drawer cycles end on the same view (drawer closed)', async ({ page }) => {
    // Post-fa605f6 contract: each open-close cycle returns the
    // active history index to baseline; the user lands back on
    // their original view with drawer closed. (history.length may
    // stay elevated due to intercept() — see test 8.)
    await setup(page)
    const start = await getNavState(page)
    await openDrawer(page)
    await closeDrawerToggle(page)
    expect((await getNavState(page)).activeChatId).toBe(start.activeChatId)
    await openDrawer(page)
    await closeDrawerToggle(page)
    const end = await getNavState(page)
    expect(end.activeChatId).toBe(start.activeChatId)
    expect(end.drawerOpen).toBe(false)
  })

  test('18. Triple cycle: chat -> settings -> chat -> back -> back exits cleanly', async ({ page }) => {
    // Stress test: navigate forward several steps and back through them,
    // verifying each pop hits the correct prior view.
    await setup(page)
    const startId = (await getNavState(page)).activeChatId

    await openDrawer(page)
    await navigateToSettings(page)
    await openDrawer(page)
    await navigateToChat(page, 0)

    await goBack(page) // -> settings
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)

    await goBack(page) // -> chat
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(false)
    expect((await getNavState(page)).activeChatId).toBe(startId)
  })

  test('19. closeDrawer via toggle consumes its sentinel without growing history', async ({ page }) => {
    // A toggle close and OS Back both traverse the drawer sentinel. History
    // length remains stable because closing moves the active index; it does not
    // push another entry.
    await setup(page)
    await openDrawer(page)
    const beforeToggle = await page.evaluate(() => history.length)
    await closeDrawerToggle(page)
    const afterToggle = await page.evaluate(() => history.length)
    // Toggle close: no history change, drawer closed.
    expect(afterToggle).toBe(beforeToggle)
    expect((await getNavState(page)).drawerOpen).toBe(false)
  })

  test('20. Back and Forward restore shell routes without reversing semantic direction', async ({ page }) => {
    await setup(page)
    const startId = (await getNavState(page)).activeChatId

    // Build chat -> settings -> chat. The final chat may have the same id as
    // the first; the view transition itself is the history edge under test.
    await openDrawer(page)
    await navigateToSettings(page)
    await openDrawer(page)
    await navigateToChat(page, 0)

    const destinationState = await page.evaluate(() => history.state)
    expect(destinationState).toMatchObject({
      __mobiusNav: true,
      kind: 'nav',
      route: { view: 'chat' },
    })
    expect(Number.isInteger(destinationState.index)).toBe(true)

    await goBack(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)
    await goBack(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(false)
    expect((await getNavState(page)).activeChatId).toBe(startId)

    // Before the indexed history model this first Forward either did nothing
    // or called handleBack again and moved the visible UI farther backward.
    await goForward(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)
    await goForward(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(false)

    // Forward rebuilt the semantic edges, so Back works again normally.
    await goBack(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)
  })

  test('20a. returning to a chat through browser history restores composer focus', async ({ page }) => {
    await setup(page, { width: 1280, height: 800 })

    const paintedComposer = page.locator(
      '[data-chat-surface="painted"] .chat__editor-content',
    )
    await paintedComposer.focus()
    await expect(paintedComposer).toBeFocused()

    // Cmd+,/. invokes this same browser traversal outside the app. The route
    // restore must carry the outgoing chat's keyboard-forward intent back to
    // its real composer, rather than leaving focus on the document body.
    // The sidebar's Apps heading opens the full Apps screen.
    await page.getByRole('button', { name: /^Apps, \d+ installed\. Open all apps$/ }).click()
    await expect(page.getByRole('region', { name: 'Installed apps' })).toBeVisible()

    await goBack(page)
    await expect(paintedComposer).toBeFocused()
  })

  test('20b. Forward to an unconsumed drawer sentinel reopens the drawer', async ({ page }) => {
    await setup(page)
    await openDrawer(page)
    expect((await getNavState(page)).drawerOpen).toBe(true)

    await goBack(page)
    expect((await getNavState(page)).drawerOpen).toBe(false)

    await goForward(page)
    expect((await getNavState(page)).drawerOpen).toBe(true)

    await goBack(page)
    expect((await getNavState(page)).drawerOpen).toBe(false)
  })

  test('20c. legacy Forward lands at app base and the next Back leaves once', async ({ page }) => {
    await setup(page)
    await openDrawer(page)
    await navigateToApp(page, 0)
    const iframe = page.locator('iframe[data-app-id]').first()
    if (await iframe.count() === 0) test.skip(true, 'no installed app available')
    const appId = await iframe.getAttribute('data-app-id')
    const appFrame = page.frames().find(frame => /\/api\/apps\/\d+\/frame/.test(frame.url()))
    if (!appFrame) test.skip(true, 'app frame did not load')

    // Drive the same wire protocol a nested app route uses, while recording
    // how many semantic closes the shell sends back to that exact frame.
    await appFrame.evaluate((ownerId) => {
      window.__mobiusBackCount = 0
      window.addEventListener('message', (event) => {
        if (event.data?.type === 'moebius:nav-back') window.__mobiusBackCount += 1
      })
      window.parent.postMessage({ type: 'moebius:nav-push', appId: ownerId }, '*')
    }, appId)
    await page.waitForFunction(() => history.state?.kind === 'app')

    await goBack(page) // consumes the app-local level
    expect((await getNavState(page)).hasCanvas).toBe(true)
    expect(await appFrame.evaluate(() => window.__mobiusBackCount)).toBe(1)

    await goForward(page) // physical entry returns; nested level cannot
    await goBack(page) // one ordinary Back leaves the app base
    expect((await getNavState(page)).hasChat).toBe(true)
    expect(await appFrame.evaluate(() => window.__mobiusBackCount)).toBe(1)
  })

  test('20e. rejected Forward restoration retires the ghost app step', async ({ page }) => {
    await setup(page)
    await openDrawer(page)
    await navigateToApp(page, 0)
    const iframe = page.locator('iframe[data-app-id]').first()
    if (await iframe.count() === 0) test.skip(true, 'no installed app available')
    const appFrame = page.frames().find(frame => /\/api\/apps\/\d+\/frame/.test(frame.url()))
    if (!appFrame) test.skip(true, 'app frame did not load')

    await appFrame.evaluate(() => {
      // Deliberately announce a reversible id the runtime never registered.
      // This models a fresh/evicted frame: its runtime-level responder must
      // explicitly reject the unknown restoration request.
      window.parent.postMessage({
        type: 'moebius:nav-push',
        label: 'report',
        requestId: 'e2e-evicted-report',
        reversible: true,
      }, '*')
    })
    await page.waitForFunction(() => history.state?.kind === 'app')
    await goBack(page)
    await goForward(page)
    await page.waitForFunction(() => history.state?.kind === 'nav', undefined, { timeout: 2000 })

    await goBack(page)
    expect((await getNavState(page)).hasChat).toBe(true)
  })
})

test.describe('Delete response boundaries', () => {
  test('a chat delete 500 keeps the live row and route intact', async ({ page }) => {
    await setup(page)
    const target = NAV_CHATS[0]
    let deleteAttempts = 0
    await page.route(new RegExp(`/api/chats/${target.id}$`), route => {
      if (route.request().method() !== 'DELETE') return route.fallback()
      deleteAttempts += 1
      return route.fulfill({
        status: 500,
        contentType: 'application/json',
        body: '{"detail":"delete failed"}',
      })
    })

    await openDrawer(page)
    await page.getByLabel('Primary navigation')
      .getByRole('button', { name: target.title, exact: true })
      .click({ button: 'right' })
    await page.getByRole('menuitem', { name: 'Delete' }).click()

    await expect.poll(() => deleteAttempts).toBe(1)
    await expect(page.getByText("Couldn't delete this chat — please try again."))
      .toBeVisible()
    await expect(
      page.getByLabel('Primary navigation')
        .getByRole('button', { name: target.title, exact: true }),
    ).toBeVisible()
    expect((await getNavState(page)).activeChatId).toBe(target.id)
  })
})

test.describe('BFCache snapshot contract', () => {
  // The fa605f6 nav model fixes the Chrome Android swipe-back "two
  // drawers" artifact STRUCTURALLY: navTo never calls pushState. The
  // user effectively stays on the same browser history entry (the
  // drawer-sentinel pushed by openDrawer) while the in-app view
  // changes via internal state + navStackRef. Chrome's BFCache for
  // the entry-being-left (the base entry) was captured BEFORE the
  // drawer was ever opened, so the swipe-back snapshot is clean.
  //
  // The two tests below lock in the load-bearing structural property
  // (no pushState in navTo) that delivers this fix.

  test('21. navTo does NOT call history.pushState', async ({ page }) => {
    // Locks in the fa605f6 model. If a future change re-introduces
    // pushState in navTo (e.g. "drawer purely visual" rewrite v2),
    // this test fails loudly. See CLAUDE.md "Navigation — desiderata"
    // for the trade-off this protects.
    await setup(page)
    await page.evaluate(() => {
      window.__pushStateCalls = 0
      const original = history.pushState.bind(history)
      history.pushState = function(...args) {
        window.__pushStateCalls++
        return original(...args)
      }
    })
    // Open drawer is allowed to push (the sentinel) — capture the
    // count after open so we can isolate navTo's contribution.
    await openDrawer(page)
    const afterOpen = await page.evaluate(() => window.__pushStateCalls)
    // Tap Settings — this triggers navTo. navTo MUST NOT pushState.
    await navigateToSettings(page)
    const afterNav = await page.evaluate(() => window.__pushStateCalls)
    expect(afterNav).toBe(afterOpen)
  })
})

test.describe('Drawer close paths converge through handleBack', () => {
  // The user-facing bug that motivated the fa605f6 restoration: every
  // path that closes the drawer (X button, overlay tap, OS back-
  // gesture) was over-popping the navStack and unexpectedly navigating
  // away from the user's deep view ("tap outside drawer takes me back
  // and to the bottom"). The fix routes all paths through
  // history.back() -> handleBack, where a drawer-first guard
  // (`if (drawerOpenRef && drawerPushedRef) close drawer; return`)
  // prevents the navStack pop. These tests lock in that contract for
  // each close path independently.

  test('concurrent close requests issue one history traversal', async ({ page }) => {
    await setup(page)
    const toggle = page.getByRole('button', { name: 'Toggle navigation' })
    await toggle.click()
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')

    const calls = await page.evaluate(() => {
      let count = 0
      history.back = () => { count += 1 }
      const overlay = document.querySelector('.drawer-overlay')
      const event = () => new PointerEvent('pointerdown', {
        bubbles: true,
        button: 0,
        isPrimary: true,
        pointerId: 1,
      })
      overlay.dispatchEvent(event())
      overlay.dispatchEvent(event())
      return count
    })
    expect(calls).toBe(1)
  })

  test('22. Outside press closes drawer without activating revealed content', async ({ page }) => {
    await setup(page)
    await openDrawer(page)
    await navigateToSettings(page)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)
    await page.evaluate(() => {
      const probe = document.createElement('button')
      probe.id = 'drawer-underlay-probe'
      probe.textContent = 'Underlying action'
      probe.style.cssText = 'position:fixed;right:8px;top:280px;z-index:80'
      probe.addEventListener('click', () => {
        probe.dataset.clicks = String(Number(probe.dataset.clicks || 0) + 1)
      })
      document.body.appendChild(probe)
    })
    await openDrawer(page)
    expect((await getNavState(page)).drawerOpen).toBe(true)
    await page.locator('.drawer-overlay').dispatchEvent('pointerdown', {
      button: 0,
      isPrimary: true,
      pointerId: 4,
      pointerType: 'touch',
    })
    expect((await getNavState(page)).drawerOpen).toBe(false)
    await page.locator('.drawer-overlay').dispatchEvent('pointerup', {
      button: 0,
      isPrimary: true,
      pointerId: 4,
      pointerType: 'touch',
    })

    // WebKit can retarget the compatibility click after the pointerdown has
    // removed the scrim. That click still belongs to the drawer dismissal.
    await page.locator('#drawer-underlay-probe').dispatchEvent('click', { detail: 1 })
    await expect(page.locator('#drawer-underlay-probe')).not.toHaveAttribute('data-clicks')

    // A genuinely new activation remains live. This also covers touch
    // sequences that never synthesize the compatibility click: pointerdown
    // releases any stale dismissal claim before the new click arrives.
    await page.locator('#drawer-underlay-probe').click()
    await expect(page.locator('#drawer-underlay-probe')).toHaveAttribute('data-clicks', '1')

    await openDrawer(page)
    await page.locator('.drawer-overlay').dispatchEvent('pointerdown', {
      button: 0,
      isPrimary: true,
      pointerId: 5,
      pointerType: 'touch',
    })
    await page.locator('.drawer-overlay').dispatchEvent('pointerup', {
      button: 0,
      isPrimary: true,
      pointerId: 5,
      pointerType: 'touch',
    })
    await page.locator('#drawer-underlay-probe').click()
    await expect(page.locator('#drawer-underlay-probe')).toHaveAttribute('data-clicks', '2')

    // The close stays local to the drawer rather than navigating Settings.
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(true)
  })

  test('22a. A deliberate drawer tap immediately after Back is not discarded', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    // Closing the drawer traverses history and arms the Android bare-click
    // guard. A fresh owner tap has its own pointerdown, so it must clear that
    // guard and reopen the drawer immediately.
    await page.evaluate(() => history.back())
    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')
    await page.getByRole('button', { name: 'Toggle navigation' }).click()
    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'true')
  })

  test('22b. Drawer scrim owns touch pans instead of the background', async ({ page }) => {
    await setup(page)
    await openDrawer(page)
    const contract = await page.evaluate(() => {
      const overlay = getComputedStyle(document.querySelector('.drawer-overlay'))
      const drawer = getComputedStyle(document.querySelector('.drawer'))
      const page = document.querySelector('.shell__content')
      // Stands in for an open app: the frame is what a touch must not reach.
      const app = page.appendChild(document.createElement('iframe'))
      const frame = getComputedStyle(app)
      const { pointerEvents: framePointerEvents, touchAction: frameTouchAction } = frame
      app.remove()
      return {
        overlayTouchAction: overlay.touchAction,
        overlayOverscroll: overlay.overscrollBehavior,
        drawerTouchAction: drawer.touchAction,
        drawerOverscroll: drawer.overscrollBehavior,
        contentOverscroll: getComputedStyle(page).overscrollBehavior,
        outsideTarget: document.elementFromPoint(400, 300)?.classList.contains('drawer-overlay'),
        framePointerEvents,
        frameTouchAction,
      }
    })
    expect(contract).toEqual({
      overlayTouchAction: 'none',
      overlayOverscroll: 'none',
      drawerTouchAction: 'pan-y pinch-zoom',
      drawerOverscroll: 'contain',
      contentOverscroll: 'none',
      outsideTarget: true,
      framePointerEvents: 'none',
      frameTouchAction: 'none',
    })
  })

  test('22c. Vertical drawer scroll does not swallow the next destination tap', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    // Reproduce the Android sequence: a noisy diagonal sample briefly looks
    // horizontal, then native pan-y takes over and emits pointercancel. The
    // immediately-following destination tap must pass; cancellation is not a
    // custom swipe completion.
    await dispatchDrawerPointerGesture(page, {
      pointerId: 37,
      points: [[180, 520], [165, 512], [165, 390]],
      terminal: 'pointercancel',
    })
    await page.getByRole('navigation', { name: 'Primary navigation' })
      .getByRole('button', { name: 'Settings', exact: true })
      .click()

    // Drawer closure proves the destination action fired. Waiting for Settings
    // data here would couple an input-ownership test to unrelated fetch latency.
    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')
  })

  test('22ca. Swipe click suppression cannot survive into a later tap', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    // Some browsers emit the swipe's synthetic click; others suppress it. Arm
    // the guard with a short horizontal swipe that snaps back, but deliberately
    // omit that generated click. The next genuine Playwright tap starts with
    // pointerdown and must clear the stale same-gesture guard before clicking.
    await dispatchDrawerPointerGesture(page, {
      pointerId: 38,
      points: [[180, 420], [150, 421]],
    })

    await page.getByRole('navigation', { name: 'Primary navigation' })
      .getByRole('button', { name: 'Settings', exact: true })
      .click()
    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')
  })

  test('22cb. A swipe-generated click cannot activate the row under its lift', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    await dispatchDrawerPointerGesture(page, {
      pointerId: 39,
      points: [[180, 420], [150, 421]],
      compatibilityClickSelector: 'button[aria-label="Settings"]',
    })

    expect((await getNavState(page)).drawerOpen).toBe(true)
    expect(await page.evaluate(() => !!document.querySelector('.settings'))).toBe(false)
  })

  test('22cc. Swipe-to-close returns transform ownership to the closed state', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    await dispatchDrawerPointerGesture(page, {
      pointerId: 40,
      points: [[260, 420], [110, 420]],
    })

    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')
    expect(await page.locator('.drawer').evaluate((drawer) => ({
      inlineTransform: drawer.style.transform,
      hidden: drawer.ariaHidden,
    }))).toEqual({ inlineTransform: '', hidden: 'true' })
  })

  test('22d. Interrupted drawer swipe cannot strand an inert panel onscreen', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    // Reproduce the mobile failure: a slight horizontal drawer drag writes an
    // inline transform, then shell navigation closes the drawer before the
    // browser delivers pointerup/pointercancel. The close state must clear that
    // imperative transform unconditionally rather than trusting a terminal
    // pointer event that may never arrive.
    await dispatchDrawerPointerGesture(page, {
      pointerId: 41,
      points: [[220, 420], [195, 420]],
      terminal: null,
    })
    expect(await page.locator('.drawer').evaluate((drawer) => drawer.style.transform))
      .toBe('translateX(-25px)')

    await page.evaluate(() => history.back())
    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')
    expect(await page.locator('.drawer').evaluate((drawer) => ({
      inlineTransform: drawer.style.transform,
      hidden: drawer.ariaHidden,
    }))).toEqual({ inlineTransform: '', hidden: 'true' })
    await expect.poll(() => page.locator('.drawer').evaluate(
      (drawer) => new DOMMatrixReadOnly(getComputedStyle(drawer).transform).m41,
    )).toBeLessThanOrEqual(-359)
  })

  test('22e. Closing input shield follows the panel instead of blocking the workspace', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)
    await page.addStyleTag({ content: `
      .drawer { transition-duration: 1s !important; }
      .drawer-close-shield--active { animation-duration: 1s !important; }
    ` })
    await page.locator('.drawer-overlay').dispatchEvent('pointerdown', {
      button: 0,
      isPrimary: true,
      pointerId: 7,
      pointerType: 'touch',
    })
    // The scrim holds the touch that dismissed it until that touch lifts (22i).
    await page.locator('.drawer-overlay').dispatchEvent('pointerup', {
      button: 0,
      isPrimary: true,
      pointerId: 7,
      pointerType: 'touch',
    })

    await expect(page.getByRole('button', { name: 'Toggle navigation' }))
      .toHaveAttribute('aria-expanded', 'false')
    const closing = await page.locator('.drawer').evaluate((drawer) => {
      const x = new DOMMatrixReadOnly(getComputedStyle(drawer).transform).m41
      const overlay = document.querySelector('.drawer-overlay')
      const shield = document.querySelector('.drawer-close-shield')
      return {
        x,
        overlayPointerEvents: getComputedStyle(overlay).pointerEvents,
        shieldPointerEvents: getComputedStyle(shield).pointerEvents,
        shieldRect: shield.getBoundingClientRect().toJSON(),
        uncoveredTarget: document.elementFromPoint(400, 300)?.className || null,
        // A quick second tap where a row still shows must not press it.
        panelTarget: document.elementFromPoint(10, 300)?.className || null,
      }
    })
    expect(closing.overlayPointerEvents).toBe('none')
    if (closing.x > -359) {
      expect(closing.shieldPointerEvents).toBe('auto')
      expect(closing.shieldRect.right).toBeLessThanOrEqual(360)
      expect(closing.uncoveredTarget).not.toContain('drawer-overlay')
      expect(closing.uncoveredTarget).not.toContain('drawer-close-shield')
      if (closing.shieldRect.right > 20) expect(closing.panelTarget).toContain('drawer-close-shield')
    }
    await expect.poll(() => page.locator('.drawer').evaluate(
      (drawer) => new DOMMatrixReadOnly(getComputedStyle(drawer).transform).m41,
    )).toBeLessThanOrEqual(-359)
    await expect(page.locator('.drawer-overlay')).toHaveCSS('pointer-events', 'none')
    await expect(page.locator('.drawer-close-shield')).toHaveCSS('pointer-events', 'none')
  })

  test('22f. Reduced motion releases the scrim in the committed close layout', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' })
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)

    const committedClose = page.evaluate(() => new Promise((resolve) => {
      const drawer = document.querySelector('.drawer')
      const overlay = document.querySelector('.drawer-overlay')
      const observer = new MutationObserver(() => {
        if (drawer.classList.contains('drawer--open')) return
        observer.disconnect()
        resolve({
          blocking: overlay.classList.contains('drawer-overlay--blocking'),
          dismissing: overlay.classList.contains('drawer-overlay--dismissing'),
          transitionProperty: getComputedStyle(drawer).transitionProperty,
        })
      })
      observer.observe(drawer, { attributes: true, attributeFilter: ['class'] })
      observer.observe(overlay, { attributes: true, attributeFilter: ['class'] })
    }))

    await page.locator('.drawer-overlay').dispatchEvent('pointerdown', {
      button: 0,
      isPrimary: true,
      pointerId: 8,
      pointerType: 'touch',
    })

    // Only the touch that dismissed the drawer still holds the scrim.
    expect(await committedClose).toEqual({
      blocking: false,
      dismissing: true,
      transitionProperty: 'none',
    })
    await page.locator('.drawer-overlay').dispatchEvent('pointerup', {
      button: 0,
      isPrimary: true,
      pointerId: 8,
      pointerType: 'touch',
    })
    // Well inside the hold's 3 s watchdog, so only the pointerup can release it.
    await expect(page.locator('.drawer-overlay'))
      .toHaveCSS('pointer-events', 'none', { timeout: 1000 })
  })

  test('22g. Swipe close leaves a click-only next activation live', async ({ page }) => {
    await setup(page, { width: 426, height: 860 })
    await openDrawer(page)
    const toggle = page.getByRole('button', { name: 'Toggle navigation' })

    await dispatchDrawerPointerGesture(page, {
      pointerId: 72,
      points: [[260, 420], [100, 422]],
    })
    await expect(toggle).toHaveAttribute('aria-expanded', 'false')

    // WebKit can omit the next pointerdown after a moved touch stream while
    // still delivering its click. The drawer's own history.back() is not an OS
    // Back gesture, so that click must remain a first-try open.
    await toggle.dispatchEvent('click', { detail: 1 })
    await expect(toggle).toHaveAttribute('aria-expanded', 'true')
  })

  test('22h. Desktop drawer resize follows pointer delta and settles lost capture', async ({ page }) => {
    await setup(page, { width: 1280, height: 800 })
    const drawer = page.locator('.drawer--persistent')
    const handle = page.getByRole('separator', { name: 'Resize navigation drawer' })
    await expect(handle).toBeVisible()

    const startWidth = await drawer.evaluate((element) => {
      element.style.left = '40px'
      return {
        client: element.getBoundingClientRect().width,
        layout: element.offsetWidth,
      }
    })
    await handle.evaluate((element) => {
      element.addEventListener('pointerdown', (event) => {
        element.dataset.testPointerId = String(event.pointerId)
        element.dataset.testPointerX = String(event.clientX)
        element.dataset.testPointerY = String(event.clientY)
      }, { once: true })
    })
    // Ask Playwright to resolve and hit-test the live handle after moving the
    // drawer. A cached bounding box can lag that style change under CI load.
    await handle.hover()
    await page.mouse.down()
    const pointer = await handle.evaluate((element) => ({
      id: Number(element.dataset.testPointerId),
      x: Number(element.dataset.testPointerX),
      y: Number(element.dataset.testPointerY),
    }))
    expect(Number.isInteger(pointer.id)).toBe(true)
    expect(Number.isFinite(pointer.x)).toBe(true)
    expect(Number.isFinite(pointer.y)).toBe(true)
    await page.mouse.move(pointer.x + 48, pointer.y)
    const released = await handle.evaluate((element) => {
      const pointerId = Number(element.dataset.testPointerId)
      if (!Number.isInteger(pointerId) || !element.hasPointerCapture(pointerId)) return false
      // A programmatic releasePointerCapture() only flushes lostpointercapture
      // on the next pointer-event dispatch, so dispatch the capture-loss event
      // the browser itself delivers when a drag's capture is interrupted.
      element.dispatchEvent(new PointerEvent('lostpointercapture', {
        pointerId,
        bubbles: true,
      }))
      return true
    })
    expect(released).toBe(true)

    await expect(drawer).not.toHaveClass(/drawer--resizing/)
    const settledWidth = await drawer.evaluate(element => ({
      client: element.getBoundingClientRect().width,
      stored: Number(localStorage.getItem('mobius:desktop-sidebar-width:v2')),
    }))
    const paintScale = startWidth.client / startWidth.layout
    expect(settledWidth.client).toBeCloseTo(startWidth.client + 48, 0)
    expect(settledWidth.stored * paintScale).toBeCloseTo(settledWidth.client, 0)
    await page.mouse.up()
  })

  for (const terminal of ['pointerup', 'pointercancel']) {
    test(`22i. The scrim keeps the touch that dismissed it until its ${terminal}`, async ({ page }) => {
      await setup(page)
      await page.evaluate(() => {
        // Inside the shell's stacking context, so it sits beneath the scrim
        // like workspace content and clear of the closing panel's shield.
        const probe = document.createElement('button')
        probe.id = 'drawer-underlay-probe'
        probe.setAttribute('aria-label', 'Underlying action')
        probe.style.cssText = 'position:fixed;right:8px;top:280px;width:40px;height:40px;z-index:50'
        probe.addEventListener('click', () => {
          probe.dataset.clicks = String(Number(probe.dataset.clicks || 0) + 1)
        })
        document.querySelector('.shell').appendChild(probe)
      })
      await openDrawer(page)
      const overlay = page.locator('.drawer-overlay')
      const touch = (type, pointerId) => overlay.dispatchEvent(type, {
        button: 0,
        isPrimary: true,
        pointerId,
        pointerType: 'touch',
      })
      const overlayOwnsProbe = () => page.evaluate(() => {
        const rect = document.getElementById('drawer-underlay-probe').getBoundingClientRect()
        return document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2)
          === document.querySelector('.drawer-overlay')
      })

      await touch('pointerdown', 51)
      await expect(page.getByRole('button', { name: 'Toggle navigation' }))
        .toHaveAttribute('aria-expanded', 'false')
      // The rest of the dismissing drag stays on the scrim instead of scrolling
      // the content beneath it.
      await expect(overlay).toHaveClass(/drawer-overlay--dismissing/)
      expect(await overlay.evaluate(el => getComputedStyle(el).pointerEvents)).toBe('auto')
      expect(await overlayOwnsProbe()).toBe(true)

      // Another finger ending does not release the dismissing touch.
      await touch(terminal, 52)
      expect(await overlay.evaluate(el => getComputedStyle(el).pointerEvents)).toBe('auto')

      await touch(terminal, 51)
      // Well inside the hold's 3 s watchdog, so only the terminal event releases it.
      await expect(overlay).toHaveCSS('pointer-events', 'none', { timeout: 1000 })
      expect(await overlayOwnsProbe()).toBe(false)
      await page.getByRole('button', { name: 'Underlying action' }).click({ timeout: 1000 })
      await expect(page.locator('#drawer-underlay-probe')).toHaveAttribute('data-clicks', '1')
    })
  }

  test('22j. An immersive takeover closes the modal drawer and its history entry', async ({ page }) => {
    const appId = 990203
    await setup(page)
    await page.route(/\/api\/apps\/(\?.*)?$/, route => {
      if (route.request().method() !== 'GET') return route.fallback()
      return route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify([{
          id: appId, name: 'Immersive App', description: '', compiled_path: '',
          chat_id: null, source_dir: null, pinned_at: null,
          cross_app_access: 'none', share_with_apps: 'none', offline_capable: false,
          updated_at: '2026-07-12T12:00:00Z',
        }]),
      })
    })
    await page.route(new RegExp(`/api/apps/${appId}/frame`), route => route.fulfill({
      status: 200,
      contentType: 'text/html',
      body: '<!doctype html><html><body style="margin:0"><div id="probe">app</div></body></html>',
    }))
    await page.route(/\/api\/auth\/app-token$/, route => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ token: 'mock-app-token' }),
    }))
    await page.goto(`${BASE}/shell/?app=${appId}`, { waitUntil: 'domcontentloaded' })
    const frame = await appFrameFor(page, appId)
    const historyEntry = () => page.evaluate(() => ({
      kind: history.state?.kind ?? null,
      entryId: history.state?.entryId ?? null,
      index: history.state?.index ?? null,
    }))
    const routeEntry = await historyEntry()

    // The owner opens the drawer while the app is still loading; the app then
    // claims immersive, which hides the drawer panel.
    await openDrawer(page)
    expect(await historyEntry()).not.toEqual(routeEntry)
    await frame.evaluate(id => window.parent.postMessage(
      { type: 'moebius:immersive', value: true, appId: id }, '*',
    ), appId)
    await expect(page.locator('.shell')).toHaveClass(/shell--immersive/)

    await expect.poll(async () => (await getNavState(page)).drawerOpen).toBe(false)
    await expect(page.locator('.drawer-overlay')).not.toHaveClass(/drawer-overlay--visible/)
    await expect(page.locator('.drawer-overlay')).toHaveCSS('pointer-events', 'none')
    await expect.poll(historyEntry).toEqual(routeEntry)

    // The next tap reaches the shell's exit control instead of an invisible scrim.
    await page.getByRole('button', { name: 'Exit full screen' }).click({ timeout: 1000 })
    await expect(page.locator('.shell')).not.toHaveClass(/shell--barhidden/)
  })

})

// ---------------------------------------------------------------------------
// Split-pane navigation (PR2 gate — design §5, §8). Appended; the 24
// invariants above are unchanged. These exercise the honest global-
// chronological Back across TWO simultaneously-visible app panes and the
// eviction-retires-history contract, which single-pane 20c cannot reach.
// ---------------------------------------------------------------------------

const PANE_APP_A = 990201
const PANE_APP_B = 990202

/** Two app panes side by side: p0 = app A (focused), p1 = app B. */
function twoAppPanes() {
  let ws = paneModel.seedFromFlatTabs([
    { kind: 'app', id: PANE_APP_A }, { kind: 'app', id: PANE_APP_B },
  ])
  ws = paneModel.setViewMode(ws, 'panes')
  ws = paneModel.moveTab(ws, `app:${PANE_APP_B}`, { root: true, edge: 'right' })
  return paneModel.focusPane(ws, 'p0')
}

async function bootTwoAppPanes(page) {
  await page.setViewportSize({ width: 1400, height: 900 })
  await page.route(/\/api\/chats\/[0-9a-f-]+\/messages$/, r => r.fulfill({ status: 202, body: '{}' }))
  await page.route(/\/api\/chats\/[0-9a-f-]+\/stream$/, r => r.fulfill({ status: 204, body: '' }))
  await page.route('**/api/chat/stop', r => r.fulfill({ status: 200, body: '{}' }))
  const apps = [
    { id: PANE_APP_A, name: 'Pane App A' },
    { id: PANE_APP_B, name: 'Pane App B' },
  ]
  await page.route(/\/api\/apps\/(\?.*)?$/, route => {
    if (route.request().method() !== 'GET') return route.fallback()
    return route.fulfill({
      status: 200, contentType: 'application/json',
      body: JSON.stringify(apps.map(a => ({
        id: a.id, name: a.name, description: '', compiled_path: '',
        chat_id: null, source_dir: null, pinned_at: null,
        cross_app_access: 'none', share_with_apps: 'none', offline_capable: false,
        updated_at: '2026-07-12T12:00:00Z',
      }))),
    })
  })
  for (const a of apps) {
    await page.route(new RegExp(`/api/apps/${a.id}/frame`), route => route.fulfill({
      status: 200, contentType: 'text/html',
      body: '<!doctype html><html><body style="margin:0"><div id="probe">app</div></body></html>',
    }))
  }
  // AppCanvas requires a scoped token before it mounts an online app frame.
  // Keep the protocol complete so these navigation checks cannot silently skip.
  await page.route(/\/api\/auth\/app-token$/, route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({ token: 'mock-app-token' }),
  }))
  // Land on the origin, then seed the canonical workspace and re-navigate so
  // the shell boots the two-pane tree.
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await seedWorkspace(page, twoAppPanes())
  await page.goto(`${BASE}/shell/?app=${PANE_APP_A}`, { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.workspace__chrome')).toHaveCount(1, { timeout: 8000 })
  await page.evaluate(() => new Promise(r =>
    requestAnimationFrame(() => requestAnimationFrame(r))))
}

async function appFrameFor(page, appId) {
  const iframe = page.locator(`iframe[data-app-id="${appId}"]`)
  await expect(iframe).toHaveCount(1, { timeout: 5000 })
  let frame = null
  await expect.poll(async () => {
    const handle = await iframe.elementHandle()
    frame = await handle?.contentFrame() ?? null
    return frame !== null
  }, {
    timeout: 5000,
    message: `app ${appId} frame attached`,
  }).toBe(true)
  return frame
}

/** Arm a frame's nav-back counter. */
async function armBackCounter(frame) {
  await frame.evaluate(() => {
    window.__navBack = 0
    window.addEventListener('message', (e) => {
      if (e && e.data && e.data.type === 'moebius:nav-back') window.__navBack += 1
    })
  })
}

test.describe('Split-pane navigation (PR2 gate)', () => {
  test('25. two visible app panes: Back routes nav-back to the topmost tagged pane', async ({ page }) => {
    await bootTwoAppPanes(page)
    const frameA = await appFrameFor(page, PANE_APP_A)
    const frameB = await appFrameFor(page, PANE_APP_B)
    expect(frameA, 'app A frame mounted').not.toBeNull()
    expect(frameB, 'app B frame mounted').not.toBeNull()

    await armBackCounter(frameA)
    await armBackCounter(frameB)

    // App A pushes a nested level, then app B pushes its own — two live
    // sentinels keyed by (paneId, appId), interleaved across the visible pair.
    await frameA.evaluate(id => window.parent.postMessage({ type: 'moebius:nav-push', appId: id }, '*'), PANE_APP_A)
    await page.waitForFunction(id => (
      history.state?.kind === 'app' && history.state?.route?.appId === id
    ), PANE_APP_A)
    await frameB.evaluate(id => window.parent.postMessage({ type: 'moebius:nav-push', appId: id }, '*'), PANE_APP_B)
    await page.waitForFunction(id => (
      history.state?.kind === 'app' && history.state?.route?.appId === id
    ), PANE_APP_B)

    // Back pops the TOPMOST tagged entry first — app B (last pushed), not A.
    await page.evaluate(() => history.back())
    await expect.poll(() => frameB.evaluate(() => window.__navBack), {
      timeout: 3000,
    }).toBe(1)
    expect(await frameA.evaluate(() => window.__navBack)).toBe(0)

    // The next Back routes to app A's level.
    await page.evaluate(() => history.back())
    await expect.poll(() => frameA.evaluate(() => window.__navBack), {
      timeout: 3000,
    }).toBe(1)
    expect(await frameB.evaluate(() => window.__navBack)).toBe(1)
  })

  test('26. closing a pane retires its app history without disturbing the sibling', async ({ page }) => {
    await bootTwoAppPanes(page)
    const frameA = await appFrameFor(page, PANE_APP_A)
    const frameB = await appFrameFor(page, PANE_APP_B)
    expect(frameA, 'app A frame mounted').not.toBeNull()
    expect(frameB, 'app B frame mounted').not.toBeNull()

    await armBackCounter(frameB)

    // App A (p0) pushes a nested level, so it owns a live sentinel + a physical
    // history entry.
    await frameA.evaluate(id => window.parent.postMessage({ type: 'moebius:nav-push', appId: id }, '*'), PANE_APP_A)
    await page.waitForFunction(id => (
      history.state?.kind === 'app' && history.state?.route?.appId === id
    ), PANE_APP_A)

    // Close app A's pane (its strip ✕). p0 collapses; app B becomes the sole
    // pane. Eviction retires app A's tagged history so the physical entry can no
    // longer nav-back a dead frame (design §5 eviction-retires-history).
    await page.locator('[data-pane-strip="p0"] .shell__tab-close').first().click()
    await page.evaluate(() => new Promise(r =>
      requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, 200)))))
    // Single pane now: app B is full-bleed and visible.
    await expect(page.locator('.shell__view--active')).toBeVisible({ timeout: 4000 })

    // Back over the retired app-A entry is absorbed (atomic semantic discard) —
    // it does NOT resurrect app A's nested level on the sibling, and it does not
    // over-pop the shell. App B stays put.
    await page.evaluate(() => history.back())
    await page.evaluate(() => new Promise(r => setTimeout(r, 400)))
    expect(await frameB.evaluate(() => window.__navBack)).toBe(0)
    expect(page.frames().includes(frameB), 'sibling app B survived the retirement').toBe(true)
    await expect(page.locator('.shell__view--active')).toBeVisible()
  })

  test('27. a visible background pane restores its reversible entry on Forward', async ({ page }) => {
    await bootTwoAppPanes(page)
    const frameA = await appFrameFor(page, PANE_APP_A)
    const frameB = await appFrameFor(page, PANE_APP_B)
    expect(frameA, 'app A frame mounted').not.toBeNull()
    expect(frameB, 'app B frame mounted').not.toBeNull()

    await armBackCounter(frameA)
    await frameB.evaluate((id) => {
      window.__navBack = 0
      window.__navForward = 0
      window.addEventListener('message', (event) => {
        const message = event?.data
        if (message?.type === 'moebius:nav-back') window.__navBack += 1
        if (message?.type === 'moebius:nav-forward') {
          window.__navForward += 1
          window.parent.postMessage({
            type: 'moebius:nav-forward-ack',
            requestId: message.requestId,
          }, '*')
        }
      })
      // B begins as the visible but unfocused pane. Its push must still be
      // accepted, attributed to p1, and focus that owner pane.
      window.parent.postMessage({
        type: 'moebius:nav-push',
        appId: id,
        requestId: 'pane-b-report',
        label: 'report',
        reversible: true,
      }, '*')
    }, PANE_APP_B)
    await page.waitForFunction(id => (
      history.state?.kind === 'app'
        && history.state?.route?.appId === id
        && history.state?.appNav?.requestId === 'pane-b-report'
    ), PANE_APP_B)

    await page.evaluate(() => history.back())
    await expect.poll(() => frameB.evaluate(() => window.__navBack)).toBe(1)
    expect(await frameA.evaluate(() => window.__navBack)).toBe(0)

    await page.evaluate(() => history.forward())
    await expect.poll(() => frameB.evaluate(() => window.__navForward)).toBe(1)

    await page.evaluate(() => history.back())
    await expect.poll(() => frameB.evaluate(() => window.__navBack)).toBe(2)
    expect(await frameA.evaluate(() => window.__navBack)).toBe(0)
  })
})

test.describe('Files mentioned in chat', () => {
  test.use({ serviceWorkers: 'block' })

  for (const width of [384, 1512]) {
    test(`opens the original file and returns to chat at ${width}px`, async ({ page }) => {
      const file = '/data/notes/a #1.html'
      const originalSource = '<h1>Original file, not executable markup</h1>'
      const observedPaths = []
      await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
      await page.route('**/api/fs/read?*', route => {
        const query = new URL(route.request().url()).searchParams
        observedPaths.push(query.get('path'))
        return query.has('meta')
          ? route.fulfill({ json: { mime_type: 'text/html', is_binary: false, downloadable: true } })
          : route.fulfill({ contentType: 'text/html', body: originalSource })
      })
      await setup(page, { width, height: 900 }, { assistantContent: `Open the file \`${file}\`.` })
      const chat = page.locator('[data-chat-surface="painted"]')
      const link = chat.getByRole('link', { name: file, exact: true })
      await link.click()
      const pane = page.getByRole('region', { name: 'File: a #1.html' })
      await expect(pane.getByLabel('File contents')).toHaveText(originalSource)
      await expect(pane.getByRole('heading', { name: 'Original file, not executable markup' })).toHaveCount(0)
      expect(observedPaths).toEqual(['notes/a #1.html', 'notes/a #1.html'])
      if (width > 1000) {
        await expect(chat).toBeVisible()
        const [chatBox, fileBox] = await Promise.all([chat.boundingBox(), pane.boundingBox()])
        expect(chatBox.x + chatBox.width).toBeLessThanOrEqual(fileBox.x + 1)
        await traverseHistory(page, 'back')
      } else {
        await expect(chat).not.toBeVisible()
        await pane.getByRole('button', { name: 'Back', exact: true }).click()
      }
      await expect(link).toBeVisible()
    })
  }

  test('a tall image fits inside the file pane', async ({ page }) => {
    const file = '/data/notes/tall.png'
    await setup(page, { width: 1512, height: 900 }, { assistantContent: `Open the file \`${file}\`.` })
    const tallPng = Buffer.from((await page.evaluate(() => {
      const canvas = Object.assign(document.createElement('canvas'), { width: 1400, height: 2700 })
      canvas.getContext('2d').fillRect(0, 0, canvas.width, canvas.height)
      return canvas.toDataURL('image/png')
    })).split(',')[1], 'base64')
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => route.fulfill(
      new URL(route.request().url()).searchParams.has('meta')
        ? { json: { mime_type: 'image/png', is_binary: true, downloadable: true } }
        : { contentType: 'image/png', body: tallPng },
    ))
    await page.locator('[data-chat-surface="painted"]').getByRole('link', { name: file, exact: true }).click()
    const pane = page.getByRole('region', { name: 'File: tall.png' })
    const image = pane.getByRole('img', { name: 'tall.png' })
    await expect.poll(() => image.evaluate(img => img.complete && img.naturalHeight)).toBe(2700)
    const [paneBox, imageBox] = await Promise.all([pane.boundingBox(), image.boundingBox()])
    expect(imageBox.y + imageBox.height).toBeLessThanOrEqual(paneBox.y + paneBox.height + 1)
    expect(imageBox.x + imageBox.width).toBeLessThanOrEqual(paneBox.x + paneBox.width + 1)
  })

  test('failed previews keep Download and Back, and Download saves the original bytes', async ({ page }) => {
    const image = '/data/notes/broken.png'
    const pdf = '/data/notes/empty.pdf'
    const reads = []
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => {
      const query = new URL(route.request().url()).searchParams
      reads.push(query.toString())
      const mime = query.get('path').endsWith('.pdf') ? 'application/pdf' : 'image/png'
      return route.fulfill(query.has('meta')
        ? { json: { mime_type: mime, is_binary: true, downloadable: true } }
        : { contentType: mime, body: query.get('path').endsWith('.pdf') ? '' : 'not an image' })
    })
    await setup(page, { width: 390, height: 844 }, { assistantContent: `Open \`${image}\` and \`${pdf}\`.` })
    const chat = page.locator('[data-chat-surface="painted"]')

    await chat.getByRole('link', { name: image, exact: true }).click()
    const imagePane = page.getByRole('region', { name: 'File: broken.png' })
    await expect(imagePane.getByText('This image couldn’t be displayed.')).toBeVisible()
    await expect(imagePane.getByRole('img')).toHaveCount(0)
    const download = page.waitForEvent('download')
    await imagePane.getByRole('button', { name: 'Download', exact: true }).click()
    expect((await download).suggestedFilename()).toBe('broken.png')
    expect(reads.at(-1)).toBe(new URLSearchParams({ path: 'notes/broken.png', raw: '1' }).toString())
    await imagePane.getByRole('button', { name: 'Back', exact: true }).click()

    await chat.getByRole('link', { name: pdf, exact: true }).click()
    const pdfPane = page.getByRole('region', { name: 'File: empty.pdf' })
    await expect(pdfPane.getByText('This PDF couldn’t be shown.')).toBeVisible()
    await expect(pdfPane.getByRole('progressbar', { name: 'Opening file' })).toHaveCount(0)
    await expect(pdfPane.getByRole('button', { name: 'Download', exact: true })).toBeVisible()
    await pdfPane.getByRole('button', { name: 'Back', exact: true }).click()
    await expect(chat.getByRole('link', { name: pdf, exact: true })).toBeVisible()
  })

  test('every page of a PDF can be read and enlarged', async ({ page }) => {
    const file = '/data/notes/paper.pdf'
    const pageObject = '<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 400]>>'
    const pdf = `%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R 4 0 R]/Count 2>>endobj\n3 0 obj${pageObject}endobj\n4 0 obj${pageObject}endobj\ntrailer<</Root 1 0 R>>\n%%EOF`
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => route.fulfill(
      new URL(route.request().url()).searchParams.has('meta')
        ? { json: { mime_type: 'application/pdf', is_binary: true, downloadable: true } }
        : { contentType: 'application/pdf', body: pdf },
    ))
    await setup(page, { width: 390, height: 844 }, { assistantContent: `Open \`${file}\`.` })
    await page.locator('[data-chat-surface="painted"]').getByRole('link', { name: file, exact: true }).click()
    const pane = page.getByRole('region', { name: 'File: paper.pdf' })
    const page1 = pane.getByRole('group', { name: 'Page 1', exact: true })
    await expect(pane.getByLabel('Page', { exact: true })).toHaveText('1 of 2')
    await pane.getByRole('button', { name: 'Next page' }).click()
    await expect(pane.getByLabel('Page', { exact: true })).toHaveText('2 of 2')
    await expect(pane.getByRole('group', { name: 'Page 2', exact: true })).toBeInViewport()
    const width = () => page1.evaluate(node => node.getBoundingClientRect().width)
    const before = await width()
    await pane.getByRole('button', { name: 'Zoom in' }).click()
    await expect.poll(width).toBeGreaterThan(before * 1.15)
  })

  test('a file past the reader cap offers the agent instead of Download', async ({ page }) => {
    const archive = '/data/notes/big.zip'
    const log = '/data/notes/big.log'
    const reads = []
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => {
      const query = new URL(route.request().url()).searchParams
      reads.push(query.toString())
      const text = query.get('path').endsWith('.log')
      if (query.has('meta')) {
        return route.fulfill({ json: { mime_type: text ? 'text/plain' : 'application/zip', is_binary: !text, downloadable: false } })
      }
      return text && query.has('head')
        ? route.fulfill({ contentType: 'text/plain', headers: { 'X-Mobius-Truncated': '1' }, body: 'first log line' })
        : route.fulfill({ status: 413, json: { detail: 'File too large to preview. Open it via the agent.' } })
    })
    await setup(page, { width: 390, height: 844 }, { assistantContent: `Open \`${archive}\` and \`${log}\`.` })
    const chat = page.locator('[data-chat-surface="painted"]')

    await chat.getByRole('link', { name: archive, exact: true }).click()
    const archivePane = page.getByRole('region', { name: 'File: big.zip' })
    await expect(archivePane.getByText('This file is too large to open here. Ask the agent to work with it instead.')).toBeVisible()
    await expect(archivePane.getByRole('button', { name: 'Download', exact: true })).toHaveCount(0)
    expect(reads.filter(query => !query.includes('meta') && query.includes('big.zip'))).toEqual([])
    await archivePane.getByRole('button', { name: 'Back', exact: true }).click()

    await chat.getByRole('link', { name: log, exact: true }).click()
    const logPane = page.getByRole('region', { name: 'File: big.log' })
    await expect(logPane.getByLabel('File contents')).toHaveText('first log line')
    await expect(logPane.getByText('Ask the agent to work with the whole file.')).toBeVisible()
    await expect(logPane.getByRole('button', { name: 'Download', exact: true })).toHaveCount(0)
  })

  test('a file chip opens at its line, and the file can be searched', async ({ page }) => {
    const source = Array.from({ length: 120 }, (_, index) => `const value${index + 1} = ${index + 1}`).join('\n')
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => route.fulfill(
      new URL(route.request().url()).searchParams.has('meta')
        ? { json: { mime_type: 'text/javascript', is_binary: false, downloadable: true } }
        : { contentType: 'text/plain', body: source },
    ))
    await setup(page, { width: 1512, height: 900 }, { assistantContent: 'See `/data/notes/values.js:90`.' })
    const chat = page.locator('[data-chat-surface="painted"]')
    const chip = chat.getByRole('link', { name: '/data/notes/values.js, line 90', exact: true })
    await expect(chip).toHaveText('values.jsline 90')
    await chip.click()
    const pane = page.getByRole('region', { name: 'File: values.js' })
    const row = pane.locator('[data-line="90"]')
    await expect(row).toBeInViewport()

    await pane.getByRole('button', { name: 'Find in file' }).click()
    await page.keyboard.type('value11')
    await expect(pane.getByRole('search').getByRole('status')).toHaveText('1 of 11')
    await page.keyboard.press('Enter')
    await expect(pane.getByRole('search').getByRole('status')).toHaveText('2 of 11')
    await page.keyboard.press('Escape')
    await expect(pane.getByRole('search')).toHaveCount(0)
  })

  // Serves files by path, and opens the first from a chat that names them all.
  async function openFiles(page, files, viewport = { width: 390, height: 844 }) {
    const paths = Object.keys(files)
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => {
      const url = new URL(route.request().url())
      const { mime, body } = files[`/data/${url.searchParams.get('path')}`]
      return route.fulfill(url.searchParams.has('meta')
        ? { json: { mime_type: mime, is_binary: mime === 'application/pdf', downloadable: true } }
        : { contentType: mime === 'application/pdf' ? mime : 'text/plain', body })
    })
    await setup(page, viewport, { assistantContent: paths.map(path => `\`${path}\``).join('\n\n') })
    const chat = page.locator('[data-chat-surface="painted"]')
    const pane = page.getByRole('region', { name: 'File: ' })
    return { chat, pane, open: path => chat.locator(`.file-chip[data-file-path="${path}"]`).click() }
  }

  test('an SVG never gets an address where its scripts could act as the shell', async ({ page, context }) => {
    const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="40"><script>document.documentElement.setAttribute("data-origin", self.origin)</script><rect width="40" height="40"/></svg>'
    const { pane, open } = await openFiles(page, {
      '/data/repo/README.md': { mime: 'text/markdown', body: '![Logo](logo.svg)' },
      '/data/repo/logo.svg': { mime: 'image/svg+xml', body: svg },
    })
    const openedOrigin = async image => {
      await expect.poll(() => image.evaluate(node => node.naturalWidth)).toBe(40)
      const tab = await context.newPage()
      await tab.goto(await image.getAttribute('src'))
      const origin = await tab.locator('svg').getAttribute('data-origin')
      await tab.close()
      return origin
    }
    await open('/data/repo/README.md')
    expect(await openedOrigin(pane.locator('.file-document img'))).toBe('null')
    await pane.getByRole('button', { name: 'Back', exact: true }).click()
    await open('/data/repo/logo.svg')
    expect(await openedOrigin(pane.locator('.file-image > img'))).toBe('null')
  })

  test('a document shows its checkboxes and SVG links, and its source when it cannot be formatted', async ({ page }) => {
    const { pane, open } = await openFiles(page, {
      '/data/plan.md': { mime: 'text/markdown', body: '- [x] Done\n- [ ] Open\n\n<svg width="20" height="20"><a href="https://example.com/"><rect width="20" height="20"/></a></svg>' },
      '/data/deep.md': { mime: 'text/markdown', body: `${'>'.repeat(20000)} deep` },
    })
    await open('/data/plan.md')
    const boxes = pane.getByRole('checkbox')
    await expect(boxes).toHaveCount(2)
    await expect(boxes.first()).toBeChecked()
    for (const box of await boxes.all()) expect((await box.boundingBox()).width).toBeGreaterThan(10)
    await expect(pane.locator('svg a')).toHaveAttribute('rel', 'noopener noreferrer')
    await pane.getByRole('button', { name: 'Back', exact: true }).click()

    await open('/data/deep.md')
    await expect(pane.getByText('This file couldn’t be formatted, so this is its source.')).toBeVisible()
    await expect(pane.locator('[data-line="1"]')).toContainText('deep')
    await expect(pane.getByRole('progressbar', { name: 'Opening file' })).toHaveCount(0)
  })

  test('a file too long for line numbers still opens at its line', async ({ page }) => {
    const body = Array.from({ length: 9000 }, (_, index) => `const aValueWithALongName${index + 1} = ${index + 1}`).join('\n')
    const { chat, pane } = await openFiles(page, {
      '/data/long.js:5000': { mime: 'text/javascript', body },
      '/data/long.js': { mime: 'text/javascript', body },
    })
    await chat.getByRole('link', { name: '/data/long.js, line 5000', exact: true }).click()
    await expect(pane.locator('.file-plain')).toBeVisible()
    await expect.poll(() => pane.evaluate(node => {
      const [range] = CSS.highlights.get('file-line') || []
      const box = node.querySelector('.file-workspace__scroll').getBoundingClientRect()
      const at = range?.getBoundingClientRect()
      return at && at.top > box.top && at.bottom < box.bottom ? range.toString() : null
    })).toBe('const aValueWithALongName5000 = 5000\n')
  })

  test('same-named files are told apart on a phone, in the message and once open', async ({ page }) => {
    const { chat, pane, open } = await openFiles(page, {
      '/data/apps/one/index.jsx': { mime: 'text/javascript', body: 'one' },
      '/data/apps/two/index.jsx': { mime: 'text/javascript', body: 'two' },
      '/data/apps/two/other.css': { mime: 'text/css', body: '' },
    })
    await expect(chat.locator('.file-chip')).toHaveText(['one/index.jsx', 'two/index.jsx', 'other.css'])
    await open('/data/apps/two/index.jsx')
    await expect(pane.getByRole('button', { name: 'Copy path: /data/apps/two/index.jsx' })).toHaveText('index.jsxappstwo')
  })

  test('page buttons step one page at a time when several pages fit on screen', async ({ page }) => {
    const count = 10
    const kids = Array.from({ length: count }, (_, index) => index + 3)
    const body = `%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[${kids.map(id => `${id} 0 R`).join(' ')}]/Count ${count}>>endobj\n${kids.map(id => `${id} 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 960 540]>>endobj`).join('\n')}\ntrailer<</Root 1 0 R>>\n%%EOF`
    const { pane, open } = await openFiles(page, { '/data/slides.pdf': { mime: 'application/pdf', body } })
    await open('/data/slides.pdf')
    const shown = pane.getByLabel('Page', { exact: true })
    const scroller = pane.getByRole('group', { name: 'slides.pdf pages' })
    // Each step is checked after its own scroll has come to rest.
    const step = async (name, to) => {
      await pane.getByRole('button', { name }).click()
      await scroller.evaluate(node => new Promise(resolve => {
        let last = -1
        const check = () => { if (node.scrollTop === last) resolve(); else { last = node.scrollTop; setTimeout(check, 100) } }
        check()
      }))
      await expect(shown).toHaveText(`${to} of ${count}`)
    }
    await expect(shown).toHaveText(`1 of ${count}`)
    for (let to = 2; to <= count; to += 1) await step('Next page', to)
    await expect(pane.getByRole('button', { name: 'Next page' })).toBeDisabled()
    for (let to = count - 1; to >= count - 3; to -= 1) await step('Previous page', to)
    // Scrolling by hand takes the count back.
    await scroller.hover()
    await page.mouse.wheel(0, -5000)
    await expect(shown).toHaveText(`1 of ${count}`)
  })

  test.describe('by touch', () => {
    test.use({ hasTouch: true, isMobile: true })

    const pdf = '%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 400]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF'
    const tapCentre = async (page, locator, times = 1) => {
      const box = await locator.boundingBox()
      for (let count = 0; count < times; count += 1) {
        await page.touchscreen.tap(box.x + box.width / 2, box.y + box.height / 2)
      }
    }

    test('a double tap zooms a picture once', async ({ page }) => {
      const { pane, open } = await openFiles(page, { '/data/big.svg': {
        mime: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="1600" height="1600"><rect width="1600" height="1600"/></svg>',
      } })
      await open('/data/big.svg')
      const level = pane.getByLabel('Zoom level')
      await expect(level).toHaveText(/\d+%/)
      const fitted = await level.textContent()
      const picture = pane.locator('.file-image')
      await tapCentre(page, picture, 2)
      await page.waitForTimeout(400)
      expect(parseInt(await level.textContent())).toBeGreaterThan(parseInt(fitted))
      await tapCentre(page, picture, 2)
      await page.waitForTimeout(400)
      await expect(level).toHaveText(fitted)
    })

    test('a tap on faded controls only brings them back', async ({ page }) => {
      const { pane, open } = await openFiles(page, { '/data/page.pdf': { mime: 'application/pdf', body: pdf } })
      await open('/data/page.pdf')
      const controls = pane.getByRole('group', { name: 'Pages and zoom' })
      const level = pane.getByLabel('Zoom level')
      const zoomIn = pane.getByRole('button', { name: 'Zoom in' })
      await expect(controls).toHaveCSS('opacity', '0', { timeout: 5000 })
      await tapCentre(page, zoomIn)
      await expect(controls).toHaveCSS('opacity', '1')
      await expect(level).toHaveText('100%')
      await tapCentre(page, zoomIn)
      await expect(level).toHaveText('120%')
    })

    test('file chips on neighbouring lines do not touch', async ({ page }) => {
      const { chat } = await openFiles(page, { '/data/a.js': { mime: 'text/javascript', body: '' } })
      await chat.locator('.file-chip').first().evaluate(node => {
        const line = node.closest('p')
        line.append(document.createElement('br'), node.cloneNode(true))
      })
      const [first, second] = await chat.locator('.file-chip').all()
      const [above, below] = [await first.boundingBox(), await second.boundingBox()]
      expect(below.y).toBeGreaterThan(above.y + above.height)
    })
  })

  test('chips keep their size while their icons arrive, and work if those never do', async ({ page }) => {
    let settle
    const answer = new Promise(resolve => { settle = resolve })
    await page.route('**/assets/fileKindArt-*.js', async route => (await answer ? route.continue() : route.abort()))
    await setup(page, { width: 390, height: 844 }, { assistantContent: 'See `/data/a.js`, `/data/b.png` and `/data/c.md`.' })
    const chips = page.locator('[data-chat-surface="painted"] .file-chip')
    const icons = chips.locator('.file-kind')
    const widths = () => chips.evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().width))
    const drawn = () => icons.evaluateAll(nodes => nodes.map(node => node.childElementCount > 0))
    await expect(icons).toHaveCount(3)
    expect(await drawn()).toEqual([false, false, true])
    const waiting = await widths()
    settle(false)
    await expect.poll(drawn).toEqual([true, true, true])
    expect(await widths()).toEqual(waiting)
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => route.fulfill(new URL(route.request().url()).searchParams.has('meta')
      ? { json: { mime_type: 'text/javascript', is_binary: false, downloadable: true } }
      : { contentType: 'text/javascript', body: 'const a = 1' }))
    await chips.first().click()
    await expect(page.getByRole('region', { name: 'File: a.js' })).toContainText('const a = 1')
  })

  test('a direct file link opens after a fresh load with a cache-buster', async ({ page }) => {
    await setup(page)
    await page.route('**/api/fs/tree?*', route => route.fulfill({ json: { root: '/data' } }))
    await page.route('**/api/fs/read?*', route => route.fulfill(
      new URL(route.request().url()).searchParams.has('meta')
        ? { json: { mime_type: 'text/plain', is_binary: false, downloadable: true } }
        : { contentType: 'text/plain', body: 'Direct-link file contents' },
    ))
    await page.goto(`${BASE}/shell/?file=%2Fdata%2Fnotes.txt&__mobius_capture=1`, { waitUntil: 'domcontentloaded' })
    const pane = page.getByRole('region', { name: 'File: notes.txt' })
    await expect(pane.getByLabel('File contents')).toHaveText('Direct-link file contents')
    await traverseHistory(page, 'back')
    await expect(pane).toHaveCount(0)
  })
})
