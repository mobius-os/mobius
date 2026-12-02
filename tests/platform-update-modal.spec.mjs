import { expectComposerValue } from './_composer.mjs'
/**
 * Behavior contracts for the platform update result dialog.
 *
 * Every platform endpoint is intercepted, so these tests exercise the real
 * Settings UI without fetching, applying, resolving, or restarting anything.
 *
 * Run: scripts/playwright-local.sh --allow-local-e2e tests/platform-update-modal.spec.mjs
 */
import { test, expect } from '@playwright/test'
import { createTaggedChat, attachCleanup } from './_chatTracker.mjs'
import * as paneModel from '../frontend/src/components/Shell/paneModel.js'
import { emptyChatPage, installMockProviderUsage, runtimeSnapshot, testChatAgentSettings } from './_chatTestPrerequisites.mjs'
import { waitForChatShell } from './_chatSession.mjs'

const BASE = process.env.MOBIUS_URL || 'http://localhost:8001'
const SAVED_AGENT = { provider: 'claude', model: 'saved-update-model', effort: 'medium' }
const UPDATE_AGENT = { provider: 'claude', model: 'chosen-update-model', effort: 'high' }

test.use({ serviceWorkers: 'block' })
attachCleanup()

async function seedTwoPaneWorkspace(page, leftChatId, rightChatId) {
  let workspace = paneModel.setViewMode(paneModel.seedFromFlatTabs([
    { kind: 'chat', id: leftChatId }, { kind: 'chat', id: rightChatId },
  ]), 'panes')
  workspace = paneModel.moveTab(workspace, `chat:${rightChatId}`, { root: true, edge: 'right' })
  workspace = paneModel.focusPane(workspace, 'p0')
  await page.addInitScript(([key, value]) => {
    localStorage.setItem(key, value)
  }, [paneModel.STORAGE_KEY, paneModel.serializeWorkspace(workspace)])
}

function parkedResolver() {
  return { target_sha: preview.target_sha, stage: 'resolve', action: 'restart', cancellable: true,
    resolver_target_sha: preview.target_sha, resolver_episode: 'd'.repeat(64) }
}
function resolverRequest() {
  return { agent: UPDATE_AGENT, target_sha: preview.target_sha, resolver_episode: 'd'.repeat(64) }
}

function platformStatus(state = 'available', overrides = {}) {
  return {
    state,
    available: state === 'available' || state === 'rolled_back',
    needs_restart: state === 'restart_needed',
    current_build_sha: '1111111111111111111111111111111111111111',
    recorded_upstream_sha: '1111111111111111111111111111111111111111',
    contained_upstream_sha: '1111111111111111111111111111111111111111',
    seed_required: false,
    conflict_paths: state === 'conflict' ? ['frontend/src/example.js'] : [],
    conflict_chat_id: null,
    unfinished_update: state === 'conflict' ? parkedResolver() : null,
    checked_target_sha: state === 'available' || state === 'conflict' ? preview.target_sha : null,
    rollback_target_sha: state === 'rolled_back' ? preview.target_sha : null,
    ...overrides,
  }
}

const preview = {
  state: 'available',
  available: true,
  actionable: true,
  operation: 'update',
  activation: { level: 'live', required_actions: [], deployment: 'self_hosted', reasons: [], guidance: [] },
  current_sha: '1111111111111111111111111111111111111111',
  target_sha: '2222222222222222222222222222222222222222',
  plan_id: 'a'.repeat(64),
  total_commits: 1,
  commits_truncated: false,
  commits: [{ sha: '22222222', subject: 'Incoming platform change' }],
  files: [],
  diff: null,
  diff_truncated: false,
  conflict_paths: [],
}

function deferred() {
  let resolve
  const promise = new Promise(done => { resolve = done })
  return { promise, resolve }
}

async function mockPlatform(page, stateRef) {
  // The chooser reads all three boundaries; no live provider or saved owner
  // preference determines which agent this reviewed job will use.
  await page.route('**/api/auth/providers/status', route => route.fulfill({ json: {
    claude: { configured: true, authenticated: true, name: 'Claude Code' },
  } }))
  await page.route('**/api/models', route => route.fulfill({ json: {
    providers: { claude: [
      { id: SAVED_AGENT.model, label: 'Saved update model', effort_levels: ['medium'] },
      { id: UPDATE_AGENT.model, label: 'Chosen update model', effort_levels: ['high'] },
    ] }, defaults: { claude: SAVED_AGENT.model },
  } }))
  await page.route('**/api/owner/model-prefs', route => {
    // A per-job choice must not overwrite the owner's saved chat preference.
    expect(route.request().method()).toBe('GET')
    return route.fulfill({ json: {
      hidden_ids: [], recent_ids: [SAVED_AGENT.model], selected_agent: SAVED_AGENT,
    } })
  })
  stateRef.agentRequests = []
  page.on('request', request => {
    if (request.method() === 'POST' && /\/api\/platform\/(park-for-agent|conflict-resolver-chat)$/.test(new URL(request.url()).pathname)) {
      stateRef.agentRequests.push({ path: new URL(request.url()).pathname, body: request.postDataJSON() })
    }
  })
  // Safety net registered before specific handlers (Playwright routes are LIFO).
  // An unmocked updater request must fail in the test, never reach the instance.
  stateRef.unexpectedMutations = []
  await page.route('**/api/platform/**', route => {
    if (route.request().method() !== 'GET') stateRef.unexpectedMutations.push(route.request().url())
    return route.fulfill({ status: 501, contentType: 'application/json',
      body: JSON.stringify({ detail: 'Unmocked platform request in test.' }) })
  })
  await page.route(/\/api\/admin\/(restart|rebuild)(?:[/?]|$)/, route => {
    if (route.request().method() !== 'GET') stateRef.unexpectedMutations.push(route.request().url())
    return route.fulfill({ status: route.request().method() === 'GET' ? 200 : 501,
      contentType: 'application/json', body: JSON.stringify(stateRef.rebuild || {
        supported: true, deployment: 'self_hosted', state: 'idle',
      }) })
  })
  await page.route('**/api/platform/status', route => {
    if (stateRef.failStatus) {
      return route.fulfill({
        status: 503,
        contentType: 'application/json',
        body: JSON.stringify({ detail: 'Status temporarily unavailable.' }),
      })
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(platformStatus(stateRef.current, stateRef.overrides)),
    })
  })
  await page.route('**/api/platform/update-preview*', route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify(stateRef.preview || preview),
  }))
  await page.route('**/api/platform/update-progress', route => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({
      plan_id: preview.plan_id,
      target_sha: preview.target_sha,
      phase: 'building',
      active: true,
      error: null,
      updated_at: Date.now() / 1000,
    }),
  }))
}

async function openSettings(page, width = 900) {
  await installMockProviderUsage(page)
  await page.setViewportSize({ width, height: 800 })
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await waitForChatShell(page, { painted: false })

  const navigationToggle = page.getByLabel('Toggle navigation')
  if (await navigationToggle.getAttribute('aria-expanded') !== 'true') {
    await navigationToggle.click()
  }
  await expect(page.locator('.drawer.drawer--open')).toBeVisible()
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  await expect(page.locator('.settings')).toBeVisible()
  return page.locator('.platform-updates')
}

async function stageUpdateAgent(page, state) {
  const picker = page.getByRole('dialog', { name: 'Choose update agent', exact: true })
  await expect(picker).toBeVisible()
  const change = picker.getByRole('button', { name: 'Change update agent', exact: true })
  await expect(change).toContainText('Saved update model')
  await expect(picker.getByRole('button', { name: 'Start update agent', exact: true })).toBeEnabled()
  expect(state.agentRequests).toEqual([])
  await change.click()
  await picker.getByRole('button', { name: /Chosen update model/ }).click()
  await expect(change).toContainText('Chosen update model')
  expect(state.agentRequests).toEqual([]) // Picking a row only stages a choice.
  return picker
}

async function confirmUpdateAgent(page, state) {
  const picker = await stageUpdateAgent(page, state)
  await picker.getByRole('button', { name: 'Start update agent', exact: true }).click()
  await expect(picker).toHaveCount(0)
}

async function openUpdateReview(page) {
  await openSettings(page)
  await expect(page.getByText('New update available', { exact: true })).toBeVisible()

  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Review update' })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Apply update' })).toBeEnabled()
  return dialog
}

test('review backdrop is owned by its tiled Settings pane', async ({ page }) => {
  const state = { current: 'available' }
  await mockPlatform(page, state)
  await page.setViewportSize({ width: 1400, height: 900 })
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  const left = await createTaggedChat(page, 'updatePaneLeft')
  const right = await createTaggedChat(page, 'updatePaneRight')
  await seedTwoPaneWorkspace(page, left.id, right.id)
  await page.goto(`${BASE}/shell/?chat=${left.id}`, { waitUntil: 'domcontentloaded' })
  await expect(page.locator('.workspace__chrome')).toBeVisible({ timeout: 8000 })

  const navigationToggle = page.getByLabel('Toggle navigation')
  if (await navigationToggle.getAttribute('aria-expanded') !== 'true') {
    await navigationToggle.click()
  }
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  const settingsPane = page.locator('[data-tab-key="settings:settings"].shell__settings-view')
  await expect(settingsPane).toBeVisible()
  // The tiled workspace exposes each rendered surface as a stable paned view;
  // `.workspace__pane` is chrome, not the sibling surface itself. Use the
  // right chat's identity rather than choosing the first non-settings
  // surface: hidden/stacked views are not the interactive sibling.
  const siblingPane = page.locator(`[data-chat-id="${right.id}"].shell__view--paned`)

  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const overlay = settingsPane.locator('.urm__overlay')
  const dialog = overlay.getByRole('dialog', { name: 'Review update' })
  await expect(dialog).toBeVisible()

  const [settingsBox, overlayBox, dialogBox, siblingBox] = await Promise.all([
    settingsPane.boundingBox(), overlay.boundingBox(), dialog.boundingBox(), siblingPane.boundingBox(),
  ])
  for (const box of [settingsBox, overlayBox, dialogBox, siblingBox]) expect(box).not.toBeNull()
  expect(Math.abs(overlayBox.x - settingsBox.x)).toBeLessThanOrEqual(1)
  expect(Math.abs(overlayBox.y - settingsBox.y)).toBeLessThanOrEqual(1)
  expect(Math.abs(overlayBox.width - settingsBox.width)).toBeLessThanOrEqual(1)
  expect(Math.abs(overlayBox.height - settingsBox.height)).toBeLessThanOrEqual(1)
  expect(Math.abs(dialogBox.x + dialogBox.width / 2 - (settingsBox.x + settingsBox.width / 2))).toBeLessThanOrEqual(1)
  expect(Math.abs(dialogBox.y + dialogBox.height / 2 - (settingsBox.y + settingsBox.height / 2))).toBeLessThanOrEqual(1)
  expect(overlayBox.x + overlayBox.width).toBeLessThanOrEqual(siblingBox.x + 1)

  // The review blocks only its owning Settings surface. The sibling chat is
  // still exposed to assistive technology and accepts ordinary input while
  // the local review remains open.
  expect(await dialog.getAttribute('aria-modal')).toBe('false')
  expect(await settingsPane.evaluate(node => ({
    rootInert: node.inert,
    inertDescendants: node.querySelectorAll('[inert]').length,
  }))).toEqual({ rootInert: false, inertDescendants: expect.any(Number) })
  const inertDescendants = await settingsPane.locator('[inert]').count()
  expect(inertDescendants).toBeGreaterThan(0)
  const siblingComposer = siblingPane.getByRole('textbox', { name: 'Message Möbius…' })
  await siblingComposer.fill('The other pane remains interactive')
  await expectComposerValue(siblingComposer, 'The other pane remains interactive')
})

test('an incomplete activation preview offers no update action', async ({ page }) => {
  const state = { current: 'available', preview: {
    ...preview, activation: { level: 'live', deployment: 'self_hosted' },
  } }
  await mockPlatform(page, state)
  await openSettings(page)
  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Review update' })
  await expect(dialog.getByText(/server has not loaded these update controls yet/)).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Try again' })).toBeEnabled()
  await expect(dialog.getByRole('button', { name: 'Apply update' })).toHaveCount(0)
  await expect(dialog.getByRole('button', { name: 'Update now', exact: true })).toHaveCount(0)
  expect(state.unexpectedMutations).toEqual([])
})

test('a clean apply closes the review and exposes the restart step', async ({ page }) => {
  const state = { current: 'available' }
  await mockPlatform(page, state)
  let appliedPlan = null
  await page.route('**/api/platform/apply', route => {
    appliedPlan = route.request().postDataJSON()
    state.current = 'restart_needed'
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'restart_needed',
        needs_restart: true,
        upstream_commit: preview.target_sha,
        merge_commit: '3333333333333333333333333333333333333333',
        conflict_paths: [],
        chat_id: null,
      }),
    })
  })

  const dialog = await openUpdateReview(page)
  await dialog.getByRole('button', { name: 'Apply update' }).click()

  await expect(dialog).toHaveCount(0)
  expect(appliedPlan).toEqual({
    plan_id: preview.plan_id,
    current_sha: preview.current_sha,
    target_sha: preview.target_sha,
  })
  const restart = page.getByRole('button', { name: 'Restart to finish' })
  await expect(restart).toBeVisible()
  await expect(restart).toBeFocused()
})

test('a staged update can review another release before one restart', async ({ page }) => {
  const state = {
    current: 'restart_needed',
    overrides: { available: true, needs_restart: true },
  }
  await mockPlatform(page, state)
  await page.route('**/api/platform/apply', route => {
    state.overrides = { available: false, needs_restart: true }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'restart_needed',
        needs_restart: true,
        upstream_commit: preview.target_sha,
        merge_commit: '3333333333333333333333333333333333333333',
        conflict_paths: [],
        chat_id: null,
      }),
    })
  })

  await page.setViewportSize({ width: 900, height: 800 })
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await waitForChatShell(page, { painted: false })
  const navigationToggle = page.getByLabel('Toggle navigation')
  if (await navigationToggle.getAttribute('aria-expanded') !== 'true') {
    await navigationToggle.click()
  }
  await page.getByRole('button', { name: 'Settings', exact: true }).click()

  await expect(page.getByText('More updates available', { exact: true })).toBeVisible()
  const review = page.getByRole('button', { name: 'Review update' })
  await expect(review).toBeVisible()
  // Opening Settings does not move focus; PlatformUpdates restores focus to its
  // action only after a review closes, which the end of this case asserts.
  await expect(page.getByRole('button', { name: 'Restart', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Restart to finish' })).toHaveCount(0)
  await review.click()

  const dialog = page.getByRole('dialog', { name: 'Review update' })
  await expect(dialog).toBeVisible()
  await dialog.getByRole('button', { name: 'Apply update' }).click()

  await expect(dialog).toHaveCount(0)
  await expect(page.getByText('Ready to restart', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Restart to finish' })).toBeFocused()
  await expect(page.getByRole('button', { name: 'Restart', exact: true })).toBeVisible()
})

test('staged-update actions stack without overflow in a narrow settings pane', async ({ page }) => {
  const state = {
    current: 'restart_needed',
    overrides: { available: true, needs_restart: true },
  }
  await mockPlatform(page, state)

  await page.setViewportSize({ width: 360, height: 780 })
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await waitForChatShell(page, { painted: false })
  const navigationToggle = page.getByLabel('Toggle navigation')
  if (await navigationToggle.getAttribute('aria-expanded') !== 'true') {
    await navigationToggle.click()
  }
  await page.getByRole('button', { name: 'Settings', exact: true }).click()

  const actions = page.locator('.platform-updates__actions').first()
  await expect(actions).toBeVisible()
  const box = await actions.boundingBox()
  const viewport = page.viewportSize()
  expect(box).not.toBeNull()
  expect(box.x).toBeGreaterThanOrEqual(0)
  expect(box.x + box.width).toBeLessThanOrEqual(viewport.width)
  await expect(page.getByRole('button', { name: 'Review update' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Restart', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Restart to finish' })).toHaveCount(0)
})

test('a blocked apply stays open, focuses its result, and shows resolver failures', async ({ page }) => {
  const state = { current: 'available' }
  await mockPlatform(page, state)
  await page.route('**/api/platform/apply', route => {
    state.current = 'conflict'
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'conflict',
        resolver_target_sha: preview.target_sha,
        resolver_episode: parkedResolver().resolver_episode,
        needs_restart: false,
        upstream_commit: preview.target_sha,
        merge_commit: null,
        conflict_paths: ['frontend/src/example.js'],
        chat_id: null,
      }),
    })
  })

  const resolver = deferred()
  await page.route('**/api/platform/conflict-resolver-chat', async route => {
    expect(route.request().postDataJSON()).toEqual(resolverRequest())
    await resolver.promise
    return route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'The recorded conflict is no longer resolvable.' }),
    })
  })

  const review = await openUpdateReview(page)
  await review.getByRole('button', { name: 'Apply update' }).click()

  const blocked = page.getByRole('dialog', { name: 'Update not applied' })
  await expect(blocked).toBeVisible()
  await expect(blocked.getByText('Your current version is still running.')).toBeVisible()

  const resolveButton = blocked.getByRole('button', { name: 'Resolve in chat' })
  await expect(resolveButton).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await expect(blocked.getByRole('button', { name: 'Not now' })).toBeFocused()
  await page.keyboard.press('Tab')
  await expect(resolveButton).toBeFocused()

  await resolveButton.click()
  const cancelledPicker = await stageUpdateAgent(page, state)
  await cancelledPicker.getByRole('button', { name: 'Close', exact: true }).click()
  await expect(cancelledPicker).toHaveCount(0)
  expect(state.agentRequests).toEqual([])
  await resolveButton.click()
  await confirmUpdateAgent(page, state)
  await expect(blocked.getByRole('button', { name: 'Opening…' })).toBeDisabled()
  // The review is a local, non-modal dialog (#1279): it does not trap Tab, and
  // its Escape handler only answers events from inside it. Put focus on the
  // dialog itself (every control is disabled) so Escape reaches that handler
  // and the pending resolve is what keeps it open.
  await blocked.focus()
  await expect(blocked).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(blocked).toBeVisible()

  resolver.resolve()
  const error = blocked.locator('.urm__error')
  await expect(error.getByRole('alert')).toContainText(
    'The recorded conflict is no longer resolvable.',
  )
  await expect(blocked.getByRole('alert')).toHaveCount(1)
  expect(state.agentRequests).toEqual([{ path: '/api/platform/conflict-resolver-chat', body: resolverRequest() }])
  await expect(blocked.getByRole('button', { name: 'Resolve in chat' })).toBeEnabled()

  await page.locator('.urm__overlay').click({ position: { x: 2, y: 2 } })
  await expect(blocked).toHaveCount(0)
  // After the dialog, the Settings conflict action finishes the update (#1395).
  await expect(page.locator('.platform-updates')
    .getByRole('button', { name: 'Finish update', exact: true })).toBeFocused()
})

test('a predicted overlap goes straight to an agent without applying', async ({ page }) => {
  const state = { current: 'available', preview: { ...preview, conflict_paths: ['frontend/src/example.js'] } }
  await mockPlatform(page, state)
  let parked = null
  await page.route('**/api/platform/park-for-agent', route => {
    parked = route.request().postDataJSON()
    state.current = 'conflict'
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(parkedResolver()) })
  })
  let opened = false
  await page.route('**/api/platform/conflict-resolver-chat', route => {
    expect(route.request().postDataJSON()).toEqual(resolverRequest())
    opened = true
    return route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify({ chat_id: 'resolver-chat', created: true, started: true }) })
  })

  await openSettings(page)
  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Review update' })
  await expect(dialog.getByText('Some of your local changes overlap this update.')).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Apply update' })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Fix with an agent' }).click()
  await confirmUpdateAgent(page, state)

  await expect.poll(() => opened).toBe(true)
  expect(parked).toEqual({ plan_id: preview.plan_id, current_sha: preview.current_sha,
    target_sha: preview.target_sha })
  expect(state.unexpectedMutations).toEqual([])
})

test('confirmed agent handoff shows pending state and sends only one reviewed plan', async ({ page }) => {
  const state = { current: 'available', preview: { ...preview, conflict_paths: ['frontend/src/example.js'] } }
  await mockPlatform(page, state)
  // This response represents a real newly created chat. Without its matching
  // read boundary, the shell's 404 recovery correctly discards the fake id.
  await page.route(/\/api\/chats\/resolver-chat(?:[/?]|$)/, route => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify(new URL(route.request().url()).pathname.endsWith('/activity')
      ? { events: [], next_before: null }
      : new URL(route.request().url()).pathname.endsWith('/runtime')
      ? runtimeSnapshot()
      : emptyChatPage({ id: 'resolver-chat', title: 'Update repair', provider: 'claude',
        ...testChatAgentSettings() })),
  }))
  const park = deferred()
  const status = deferred()
  let parkCount = 0
  let resolverCount = 0
  await page.route('**/api/platform/park-for-agent', async route => {
    parkCount += 1
    expect(route.request().postDataJSON()).toEqual({
      plan_id: preview.plan_id, current_sha: preview.current_sha, target_sha: preview.target_sha,
    })
    await park.promise
    state.current = 'conflict'
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(parkedResolver()) })
  })
  await page.route('**/api/platform/conflict-resolver-chat', route => {
    resolverCount += 1
    expect(route.request().postDataJSON()).toEqual(resolverRequest())
    return route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify({ chat_id: 'resolver-chat', created: true, started: true }) })
  })

  await openSettings(page)
  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Review update' })
  const fix = dialog.getByRole('button', { name: 'Fix with an agent' })
  await expect(fix).toBeEnabled()
  // Both events run before React has a chance to commit the disabled button.
  await fix.evaluate(button => { button.click(); button.click() })
  const picker = await stageUpdateAgent(page, state)
  // Confirming twice in the same task still resolves one choice and one plan.
  await picker.getByRole('button', { name: 'Start update agent', exact: true })
    .evaluate(button => { button.click(); button.click() })
  await expect(picker).toHaveCount(0)
  await expect(dialog.getByRole('status')).toContainText('Preparing the reviewed update for an agent')
  await expect(dialog.getByRole('button', { name: 'Preparing…' })).toBeDisabled()
  await expect(dialog.getByRole('button', { name: 'Not now' })).toBeDisabled()
  await expect(dialog.getByRole('button', { name: 'Close' })).toBeDisabled()
  await page.keyboard.press('Escape')
  await expect(dialog).toBeVisible()
  await expect.poll(() => parkCount).toBe(1)
  expect(resolverCount).toBe(0)

  // The confirmed resolver can be previewed even if the follow-up status read stalls.
  await page.route('**/api/platform/status', async route => {
    await status.promise
    return route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify(platformStatus('conflict')) })
  })
  park.resolve()
  await expect.poll(() => resolverCount).toBe(1)
  const chatPreview = page.getByRole('dialog', { name: 'Update repair', exact: true })
  const fullChat = page.locator('[data-chat-id="resolver-chat"]')
  await expect(chatPreview).toBeVisible()
  await expect(fullChat).not.toBeVisible()
  await chatPreview.getByRole('link', { name: 'Open chat', exact: true }).click()
  // Internal shell navigation is workspace-owned, not a URL change.
  await expect(fullChat).toBeVisible()
  await expect(chatPreview).toHaveCount(0)
  status.resolve()
  expect(state.agentRequests).toEqual([
    { path: '/api/platform/park-for-agent', body: {
      plan_id: preview.plan_id, current_sha: preview.current_sha, target_sha: preview.target_sha,
    } },
    { path: '/api/platform/conflict-resolver-chat', body: resolverRequest() },
  ])
  expect(state.unexpectedMutations).toEqual([])
})

for (const dismiss of ['Close', 'Escape']) test(`cancelling the agent picker with ${dismiss} does not park a plan or open a chat`, async ({ page }) => {
  const state = { current: 'available', preview: { ...preview, conflict_paths: ['frontend/src/example.js'] } }
  await mockPlatform(page, state)
  await openSettings(page)
  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const review = page.getByRole('dialog', { name: 'Review update' })
  await review.getByRole('button', { name: 'Fix with an agent' }).click()
  const picker = await stageUpdateAgent(page, state)
  if (dismiss === 'Escape') await page.keyboard.press('Escape')
  else await picker.getByRole('button', { name: 'Close', exact: true }).click()
  await expect(picker).toHaveCount(0)
  await expect(review.getByRole('button', { name: 'Fix with an agent' })).toBeEnabled()
  expect(state.agentRequests).toEqual([])
  expect(state.unexpectedMutations).toEqual([])
  // Reopening recovers the saved agent, not the cancelled draft.
  await review.getByRole('button', { name: 'Fix with an agent' }).click()
  await expect(picker.getByRole('button', { name: 'Change update agent' })).toContainText('Saved update model')
  await picker.getByRole('button', { name: 'Close', exact: true }).click()
  await expect(picker).toHaveCount(0)
  expect(state.agentRequests).toEqual([])
})

for (const failure of ['http', 'network']) test(`agent handoff reports ${failure} park failure without opening a chat`, async ({ page }) => {
  const state = { current: 'available', preview: { ...preview, conflict_paths: ['frontend/src/example.js'] } }
  await mockPlatform(page, state)
  let parkCount = 0
  let resolverCount = 0
  await page.route('**/api/platform/park-for-agent', route => {
    parkCount += 1
    return failure === 'network' ? route.abort('failed') : route.fulfill({
      status: 409, contentType: 'application/json',
      body: JSON.stringify({ detail: { message: 'The reviewed plan is stale.' } }),
    })
  })
  await page.route('**/api/platform/conflict-resolver-chat', route => {
    resolverCount += 1
    return route.fulfill({ status: 501 })
  })

  await openSettings(page)
  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Review update' })
  await dialog.getByRole('button', { name: 'Fix with an agent' }).click()
  await confirmUpdateAgent(page, state)
  await expect(dialog.getByRole('alert')).toContainText(failure === 'network'
    ? 'Couldn’t reach Möbius. Check the update status before trying again.'
    : 'The reviewed plan is stale.')
  await expect(dialog.getByRole('button', { name: 'Fix with an agent' })).toBeEnabled()
  expect(parkCount).toBe(1)
  expect(resolverCount).toBe(0)
  expect(state.agentRequests).toEqual([{ path: '/api/platform/park-for-agent', body: {
    plan_id: preview.plan_id, current_sha: preview.current_sha, target_sha: preview.target_sha,
  } }])
  expect(state.unexpectedMutations).toEqual([])
})

test('an update waiting for its resolver can be cancelled from Settings', async ({ page }) => {
  const waiting = { ...parkedResolver(), cancel_episode: '9'.repeat(64) }
  const state = { current: 'conflict', overrides: { unfinished_update: waiting } }
  await mockPlatform(page, state)
  let cancelled = false
  await page.route(/\/api\/platform\/unfinished-update\?/, route => {
    cancelled = route.request().method() === 'DELETE'
      && new URL(route.request().url()).searchParams.get('cancel_episode') === waiting.cancel_episode
    state.current = 'available'
    state.overrides = {}
    return route.fulfill({ status: 204 })
  })

  const updates = await openSettings(page)
  await updates.getByRole('button', { name: 'Cancel update' }).click()

  await expect.poll(() => cancelled).toBe(true)
  await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toBeVisible()
  await expect(updates.getByRole('button', { name: 'Cancel update' })).toHaveCount(0)
  expect(state.unexpectedMutations).toEqual([])
})

test('a rolled-back apply stays open with an explicit repair action', async ({ page }) => {
  const state = { current: 'available' }
  await mockPlatform(page, state)
  await page.route('**/api/platform/apply', route => {
    state.current = 'rolled_back'
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'rolled_back',
        needs_restart: false,
        upstream_commit: preview.target_sha,
        merge_commit: null,
        conflict_paths: [],
        chat_id: null,
      }),
    })
  })

  const review = await openUpdateReview(page)
  await review.getByRole('button', { name: 'Apply update' }).click()

  const result = page.getByRole('dialog', { name: 'Update rolled back' })
  await expect(result).toBeVisible()
  await expect(result.getByText('Your earlier source was restored.')).toBeVisible()
  await expect(result.getByRole('button', { name: 'Fix with an agent' })).toBeFocused()
  await result.getByRole('button', { name: 'Not now' }).click()
  await expect(result).toHaveCount(0)
  await expect(page.getByText('Update needs repair', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Ask Möbius', exact: true })).toBeFocused()
})

test('a clean apply remains truthful when every follow-up status read fails', async ({ page }) => {
  const state = { current: 'available', failStatus: false }
  await mockPlatform(page, state)
  await page.route('**/api/platform/apply', route => {
    state.failStatus = true
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'restart_needed',
        needs_restart: true,
        upstream_commit: preview.target_sha,
        merge_commit: '3333333333333333333333333333333333333333',
        conflict_paths: [],
        chat_id: null,
      }),
    })
  })

  const review = await openUpdateReview(page)
  await review.getByRole('button', { name: 'Apply update' }).click()

  await expect(review).toHaveCount(0)
  await expect(
    page.locator('.platform-updates').getByText('Ready to restart', { exact: true }),
  ).toBeVisible()
  await expect(page.getByRole('button', { name: 'Restart to finish' })).toBeFocused()
})

test('a conflict result closes to truthful repair state when status reads fail', async ({ page }) => {
  const state = { current: 'available', failStatus: false }
  await mockPlatform(page, state)
  await page.route('**/api/platform/apply', route => {
    state.failStatus = true
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'conflict',
        resolver_target_sha: preview.target_sha,
        resolver_episode: parkedResolver().resolver_episode,
        needs_restart: false,
        upstream_commit: preview.target_sha,
        merge_commit: null,
        conflict_paths: ['frontend/src/example.js'],
        chat_id: null,
      }),
    })
  })

  const review = await openUpdateReview(page)
  await review.getByRole('button', { name: 'Apply update' }).click()

  const result = page.getByRole('dialog', { name: 'Update not applied' })
  await expect(result).toBeVisible()
  await result.getByRole('button', { name: 'Not now' }).click()
  await expect(result).toHaveCount(0)
  await expect(page.getByText('Update blocked', { exact: true })).toBeVisible()
  // A stale conflict has to be reread before starting a resolver.
  await expect(page.locator('.platform-updates')
    .getByRole('button', { name: 'Recheck status', exact: true })).toBeFocused()
})

test('a rollback result offers a status recheck before repair when status reads fail', async ({ page }) => {
  const state = { current: 'available', failStatus: false }
  await mockPlatform(page, state)
  await page.route('**/api/platform/apply', route => {
    state.failStatus = true
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'rolled_back',
        needs_restart: false,
        upstream_commit: preview.target_sha,
        merge_commit: null,
        conflict_paths: [],
        chat_id: null,
      }),
    })
  })

  const review = await openUpdateReview(page)
  await review.getByRole('button', { name: 'Apply update' }).click()

  const result = page.getByRole('dialog', { name: 'Update rolled back' })
  await expect(result).toBeVisible()
  await expect(result.getByRole('button', { name: 'Recheck status' })).toBeFocused()
  await result.getByRole('button', { name: 'Not now' }).click()
  await expect(result).toHaveCount(0)
  await expect(page.getByText('Update needs repair', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Recheck status', exact: true })).toBeFocused()
})

for (const [label, body] of [
  ['malformed', '{'],
  ['missing state', '{}'],
  ['unknown state', JSON.stringify({ state: 'future_state' })],
]) {
  test(`${label} successful apply results fail open and route to repair`, async ({ page }) => {
    const state = { current: 'available' }
    await mockPlatform(page, state)
    await page.route('**/api/platform/apply', route => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body,
    }))

    const review = await openUpdateReview(page)
    await review.getByRole('button', { name: 'Apply update' }).click()
    await expect(review).toBeVisible()
    await expect(review.getByRole('heading', { name: 'This update needs help' })).toBeVisible()
    await expect(review.getByRole('button', { name: 'Fix with an agent' })).toBeFocused()
    const failure = review.locator('.urm__error details')
    await expect(failure).not.toHaveAttribute('open', '')
    await failure.getByText('Failure details', { exact: true }).click()
    await expect(failure).toContainText('The update returned an unexpected result.')
    await expect(review.getByRole('button', { name: 'Apply update' })).toHaveCount(0)
  })
}

test('Escape and dismissal stay gated while Apply is pending', async ({ page }) => {
  const state = { current: 'available' }
  await mockPlatform(page, state)
  const apply = deferred()
  await page.route('**/api/platform/apply', async route => {
    await apply.promise
    state.current = 'restart_needed'
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'restart_needed',
        needs_restart: true,
        upstream_commit: preview.target_sha,
        merge_commit: '3333333333333333333333333333333333333333',
        conflict_paths: [],
        chat_id: null,
      }),
    })
  })

  const dialog = await openUpdateReview(page)
  await dialog.getByRole('button', { name: 'Apply update' }).click()
  await expect(dialog.getByRole('button', { name: 'Updating…' })).toBeDisabled()
  // The progress notice follows the phase the apply reports, so it may already
  // have moved past 'Preparing the update…' by the time it is read.
  await expect(dialog.locator('.urm__notice[role="status"]')).toHaveText(
    /Preparing the update…|Getting the reviewed version…|Combining the update with your local changes…|Checking the update…|Getting everything ready…|Finishing the update…/,
  )
  await expect(dialog.getByRole('button', { name: 'Not now' })).toBeDisabled()
  await expect(dialog.getByRole('button', { name: 'Close' })).toBeDisabled()

  await page.keyboard.press('Escape')
  await expect(dialog).toBeVisible()

  apply.resolve()
  await expect(dialog).toHaveCount(0)
})

const imageActivation = {
  level: 'image_rebuild', required_actions: ['image_rebuild'], deployment: 'self_hosted',
  reasons: [{ code: 'baked_runtime', summary: 'Container runtime changed.', paths: ['backend/runtime/example.py'] }],
  guidance: [],
}

function finishPreview(overrides = {}) {
  return { ...preview, available: false, actionable: true, operation: 'finish',
    state: 'activation_needed', target_sha: preview.current_sha,
    activation: imageActivation, commits: [], total_commits: 0, ...overrides }
}

test('an installed image update can finish without a newer source release', async ({ page }) => {
  const state = { current: 'activation_needed',
    overrides: { available: false, activation: imageActivation }, preview: finishPreview(),
    rebuild: { supported: true, state: 'no_change', expected_sha: preview.current_sha } }
  await mockPlatform(page, state)
  const updates = await openSettings(page)
  await expect(updates.getByRole('button', { name: 'Finish update', exact: true })).toBeVisible()
  await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toHaveCount(0)
  const request = page.waitForRequest('**/api/platform/update-preview?intent=finish')
  await updates.getByRole('button', { name: 'Finish update', exact: true }).click()
  await request
  const dialog = page.getByRole('dialog', { name: 'Finish update' })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Update now', exact: true })).toBeEnabled()
  await expect(dialog.getByText('Make the installed update active')).toBeVisible()
  await expect(dialog.getByText('There’s nothing to apply. This update is already complete.')).toHaveCount(0)
  expect(state.unexpectedMutations).toEqual([])
})

test('finish submits the exact reviewed installed plan', async ({ page }) => {
  const installed = finishPreview({ activation: { ...imageActivation, deployment: 'railway' },
    image_digest: `sha256:${'b'.repeat(64)}` })
  const state = { current: 'activation_needed',
    overrides: { available: false, activation: imageActivation }, preview: installed,
    rebuild: { supported: true, state: 'no_change', expected_sha: installed.target_sha } }
  await mockPlatform(page, state)
  await page.route('**/api/health', route => route.fulfill({ status: 200,
    contentType: 'application/json', body: JSON.stringify({ status: 'ok', boot_id: 'before' }) }))
  let submitted = null
  await page.route('**/api/platform/rebuild', route => {
    submitted = route.request().postDataJSON()
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
      supported: true, deployment: 'railway', state: 'no_change', expected_sha: installed.target_sha,
    }) })
  })
  const updates = await openSettings(page)
  const request = page.waitForRequest('**/api/platform/update-preview?intent=finish')
  await updates.getByRole('button', { name: 'Finish update', exact: true }).click()
  await request
  const dialog = page.getByRole('dialog', { name: 'Finish update' })
  await dialog.getByRole('button', { name: 'Update now', exact: true }).click()
  await expect(dialog).toHaveCount(0)
  expect(submitted).toEqual({ plan_id: installed.plan_id, current_sha: installed.current_sha,
    target_sha: installed.target_sha, image_digest: installed.image_digest })
  expect(state.unexpectedMutations).toEqual([])
})

test('a failed container result survives reopening Settings without an unsolicited alert', async ({ page }) => {
  const state = { current: 'activation_needed', overrides: { available: false, activation: imageActivation },
    rebuild: { supported: true, state: 'failed', expected_sha: preview.current_sha,
      updated_at: '2026-09-05T11:00:00Z', error: 'The reviewed image could not start.' } }
  await mockPlatform(page, state)
  let updates = await openSettings(page)
  const error = 'The reviewed image could not start.'
  await expect(updates.getByText(error)).not.toBeVisible()
  await expect(updates.getByRole('button', { name: 'Ask Möbius', exact: true })).toBeVisible()
  await expect(updates.getByText('Details and maintenance', { exact: true })).toHaveCount(0)
  // A full reload exercises a fresh component with no in-memory request owner.
  updates = await openSettings(page)
  await expect(updates.getByText(error)).not.toBeVisible()
  await expect(updates.getByRole('button', { name: 'Ask Möbius', exact: true })).toBeEnabled()
  expect(state.unexpectedMutations).toEqual([])
})

test('server restart completion confirms on the pressed button and an unconfirmed prompt performs no mutation', async ({ page }) => {
  const state = { current: 'restart_needed', overrides: { available: false, needs_restart: true,
    activation: { level: 'server_restart', required_actions: ['server_restart'], deployment: 'self_hosted', reasons: [], guidance: [] } } }
  await mockPlatform(page, state)
  const updates = await openSettings(page)
  await updates.getByRole('button', { name: 'Restart to finish' }).click()
  // The first press arms that same button as its own confirmation.
  await expect(updates.getByRole('button', { name: 'Confirm restart' })).toBeEnabled()
  await expect(updates.getByText(/briefly pauses active chats/)).toBeVisible()
  expect(state.unexpectedMutations).toEqual([])
  // Left unconfirmed, the prompt expires and nothing restarts.
  await expect(updates.getByRole('button', { name: 'Restart to finish' })).toBeVisible({ timeout: 6000 })
  await expect(updates.getByText(/briefly pauses active chats/)).toHaveCount(0)
  expect(state.unexpectedMutations).toEqual([])
})

test('technical changes stay behind an optional disclosure in the review', async ({ page }) => {
  const state = { current: 'available', preview: { ...preview,
    files: [{ path: 'frontend/src/example.js', status: 'M', insertions: 1, deletions: 1 }],
    diff: 'diff --git a/frontend/src/example.js b/frontend/src/example.js\n--- a/frontend/src/example.js\n+++ b/frontend/src/example.js\n@@ -1 +1 @@\n-old\n+new\n' } }
  await mockPlatform(page, state)
  const dialog = await openUpdateReview(page)
  const technical = dialog.locator('details.urm__technical')
  await expect(technical).not.toHaveAttribute('open', '')
  await expect(dialog.getByRole('heading', { name: 'What to expect' })).toBeVisible()
  await expect(dialog.getByText('Incoming platform change')).not.toBeVisible()
  await technical.locator('summary').first().click()
  await expect(dialog.getByText('Incoming platform change')).toBeVisible()
  await expect(technical.getByTitle('frontend/src/example.js', { exact: true })).toBeVisible()
  expect(state.unexpectedMutations).toEqual([])
})
