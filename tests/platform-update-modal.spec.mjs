import { expectComposerValue } from './_composer.mjs'
/**
 * Behavior contracts for the platform update review and Settings' Updates row.
 *
 * The review starts an update and closes; the Updates row then owns its
 * progress and every outcome (restart step, overlap, rollback, error). Every
 * platform endpoint is intercepted, so these tests exercise the real Settings
 * UI without fetching, applying, resolving, or restarting anything.
 *
 * Run: scripts/playwright-local.sh --allow-local-e2e tests/platform-update-modal.spec.mjs
 */
import { test, expect } from '@playwright/test'
import { createTaggedChat, attachCleanup } from './_chatTracker.mjs'
import * as paneModel from '../frontend/src/components/Shell/paneModel.js'
import { emptyChatPage, installMockProviderUsage, runtimeSnapshot, testChatAgentSettings } from './_chatTestPrerequisites.mjs'
import { waitForChatShell } from './_chatSession.mjs'
import { seedWorkspace } from './_workspaceSeed.mjs'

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
  await seedWorkspace(page, workspace)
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

// The chooser lists the chat picker's models; each row is a pressed-state button.
function agentRows(picker) {
  return {
    saved: picker.getByRole('button', { name: /Saved update model/ }),
    chosen: picker.getByRole('button', { name: /Chosen update model/ }),
  }
}

async function stageUpdateAgent(page, state) {
  const picker = page.getByRole('dialog', { name: 'Update agent', exact: true })
  await expect(picker).toBeVisible()
  const { saved, chosen } = agentRows(picker)
  // It starts on the owner's latest chat agent.
  await expect(saved).toHaveAttribute('aria-pressed', 'true')
  await expect(chosen).toHaveAttribute('aria-pressed', 'false')
  await expect(picker.getByRole('button', { name: 'Start update agent', exact: true })).toBeEnabled()
  expect(state.agentRequests).toEqual([])
  await chosen.click()
  await expect(chosen).toHaveAttribute('aria-pressed', 'true')
  await expect(saved).toHaveAttribute('aria-pressed', 'false')
  expect(state.agentRequests).toEqual([]) // Picking a row only stages a choice.
  return picker
}

async function confirmUpdateAgent(page, state) {
  const picker = await stageUpdateAgent(page, state)
  await picker.getByRole('button', { name: 'Start update agent', exact: true }).click()
  await expect(picker).toHaveCount(0)
}

// Settings' Updates row. Its status line takes focus when Apply hands it the run.
function updatesRow(page) {
  return page.locator('.platform-updates')
}

const APPLY_PROGRESS = /^(?:Preparing the update|Getting the reviewed version|Combining the update with your local changes|Checking that your local changes still work on this version\. This can take several minutes|Checking the update|Getting everything ready|Finishing the update)… \d/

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

test('Apply closes the review and the Updates row shows its progress, then the restart step', async ({ page }) => {
  const state = { current: 'available' }
  await mockPlatform(page, state)
  const apply = deferred()
  const appliedPlans = []
  await page.route('**/api/platform/apply', async route => {
    appliedPlans.push(route.request().postDataJSON())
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

  // The review never holds the pane while the update runs: the row owns it.
  await expect(dialog).toHaveCount(0)
  const updates = updatesRow(page)
  const progress = updates.getByText(APPLY_PROGRESS)
  await expect(progress).toBeVisible()
  // The row's action is disabled for the run, so focus lands on its status
  // line instead of falling to the page.
  await expect(progress).toBeFocused()
  // Nothing in the row can start a second update or a restart meanwhile.
  await expect(updates.getByRole('button', { name: 'Updating…', exact: true })).toBeDisabled()
  await expect(updates.getByRole('button', { name: 'Restart', exact: true })).toBeDisabled()
  await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toHaveCount(0)
  await expect.poll(() => appliedPlans.length).toBe(1)
  expect(appliedPlans).toEqual([{
    plan_id: preview.plan_id,
    current_sha: preview.current_sha,
    target_sha: preview.target_sha,
  }])
  // With the review gone there is nothing left for Escape to dismiss: it
  // neither leaves Settings, reopens the review, nor touches the running update.
  await page.keyboard.press('Escape')
  await expect(page.locator('.settings')).toBeVisible()
  await expect(page.getByRole('dialog', { name: 'Review update' })).toHaveCount(0)
  await expect(progress).toBeFocused()
  await expect(updates.getByRole('button', { name: 'Updating…', exact: true })).toBeDisabled()
  expect(appliedPlans).toHaveLength(1)

  apply.resolve()
  const ready = updates.getByText('Ready to restart', { exact: true })
  await expect(ready).toBeVisible()
  // Focus stays on the status line, which now names the next step; it never
  // jumps onto the restart action by itself.
  await expect(ready).toBeFocused()
  await expect(updates.getByRole('button', { name: 'Restart to finish' })).toBeEnabled()
  expect(appliedPlans).toHaveLength(1)
  expect(state.unexpectedMutations).toEqual([])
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
  await expect(page.getByRole('button', { name: 'Restart', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Restart to finish' })).toHaveCount(0)
  await review.click()

  const dialog = page.getByRole('dialog', { name: 'Review update' })
  await expect(dialog).toBeVisible()
  await dialog.getByRole('button', { name: 'Apply update' }).click()

  await expect(dialog).toHaveCount(0)
  // One restart now finishes both staged updates; the row's status says so
  // and keeps the focus Apply gave it.
  const ready = updatesRow(page).getByText('Ready to restart', { exact: true })
  await expect(ready).toBeVisible()
  await expect(ready).toBeFocused()
  await expect(page.getByRole('button', { name: 'Restart to finish' })).toBeEnabled()
  await expect(page.getByRole('button', { name: 'Review update' })).toHaveCount(0)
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

test('a blocked apply is finished from the Updates row with one chosen agent, and shows resolver failures', async ({ page }) => {
  const state = { current: 'available' }
  await mockPlatform(page, state)
  await page.route('**/api/platform/apply', route => {
    state.current = 'conflict'
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        state: 'conflict',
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
    expect(route.request().postDataJSON()).toEqual({ agent: UPDATE_AGENT })
    await resolver.promise
    return route.fulfill({
      status: 409,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'The recorded conflict is no longer resolvable.' }),
    })
  })

  const review = await openUpdateReview(page)
  await review.getByRole('button', { name: 'Apply update' }).click()

  await expect(review).toHaveCount(0)
  const updates = updatesRow(page)
  const blocked = updates.getByText('Update blocked', { exact: true })
  await expect(blocked).toBeVisible()
  await expect(blocked).toBeFocused()
  // The row's conflict action finishes the update (#1395).
  const finish = updates.getByRole('button', { name: 'Finish update', exact: true })
  await expect(finish).toBeEnabled()

  await finish.click()
  const cancelledPicker = await stageUpdateAgent(page, state)
  await cancelledPicker.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(cancelledPicker).toHaveCount(0)
  expect(state.agentRequests).toEqual([])
  await expect(finish).toBeEnabled()
  await finish.click()
  await confirmUpdateAgent(page, state)
  // While the resolver chat is being opened, the row cannot ask for another.
  await expect(updates.getByRole('button', { name: 'Updating…', exact: true })).toBeDisabled()
  await expect(finish).toHaveCount(0)

  resolver.resolve()
  const failure = updates.getByRole('alert').filter({ hasText: 'The recorded conflict is no longer resolvable.' })
  await expect(failure).toBeVisible()
  await expect(failure).toHaveCount(1)
  await expect(blocked).toBeVisible()
  await expect(finish).toBeEnabled()
  expect(state.agentRequests).toEqual([{ path: '/api/platform/conflict-resolver-chat', body: { agent: UPDATE_AGENT } }])
  expect(state.unexpectedMutations).toEqual([])
})

test('a predicted overlap goes straight to an agent without applying', async ({ page }) => {
  const state = { current: 'available', preview: { ...preview, conflict_paths: ['frontend/src/example.js'] } }
  await mockPlatform(page, state)
  let parked = null
  await page.route('**/api/platform/park-for-agent', route => {
    parked = route.request().postDataJSON()
    state.current = 'conflict'
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
      target_sha: preview.target_sha, stage: 'resolve', action: 'restart', cancellable: true,
    }) })
  })
  let opened = false
  await page.route('**/api/platform/conflict-resolver-chat', route => {
    expect(route.request().postDataJSON()).toEqual({ agent: UPDATE_AGENT })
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
    return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({
      target_sha: preview.target_sha, stage: 'resolve', action: 'restart', cancellable: true,
    }) })
  })
  await page.route('**/api/platform/conflict-resolver-chat', route => {
    resolverCount += 1
    expect(route.request().postDataJSON()).toEqual({ agent: UPDATE_AGENT })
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

  // The resolver's confirmed chat must open even if the follow-up status read stalls.
  await page.route('**/api/platform/status', async route => {
    await status.promise
    return route.fulfill({ status: 200, contentType: 'application/json',
      body: JSON.stringify(platformStatus('conflict')) })
  })
  park.resolve()
  await expect.poll(() => resolverCount).toBe(1)
  // The resolver chat opens as Settings' read-only repair preview, not a URL change.
  await expect(page.getByRole('dialog', { name: 'Update repair', exact: true })).toBeVisible()
  status.resolve()
  expect(state.agentRequests).toEqual([
    { path: '/api/platform/park-for-agent', body: {
      plan_id: preview.plan_id, current_sha: preview.current_sha, target_sha: preview.target_sha,
    } },
    { path: '/api/platform/conflict-resolver-chat', body: { agent: UPDATE_AGENT } },
  ])
  expect(state.unexpectedMutations).toEqual([])
})

for (const dismiss of ['Cancel', 'Escape']) test(`cancelling the agent picker with ${dismiss} does not park a plan or open a chat`, async ({ page }) => {
  const state = { current: 'available', preview: { ...preview, conflict_paths: ['frontend/src/example.js'] } }
  await mockPlatform(page, state)
  await openSettings(page)
  await page.getByRole('button', { name: 'Review update', exact: true }).click()
  const review = page.getByRole('dialog', { name: 'Review update' })
  await review.getByRole('button', { name: 'Fix with an agent' }).click()
  const picker = await stageUpdateAgent(page, state)
  if (dismiss === 'Escape') await page.keyboard.press('Escape')
  else await picker.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(picker).toHaveCount(0)
  await expect(review.getByRole('button', { name: 'Fix with an agent' })).toBeEnabled()
  expect(state.agentRequests).toEqual([])
  expect(state.unexpectedMutations).toEqual([])
  // Reopening recovers the saved agent, not the cancelled draft.
  await review.getByRole('button', { name: 'Fix with an agent' }).click()
  const { saved, chosen } = agentRows(picker)
  await expect(saved).toHaveAttribute('aria-pressed', 'true')
  await expect(chosen).toHaveAttribute('aria-pressed', 'false')
  await picker.getByRole('button', { name: 'Cancel', exact: true }).click()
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
  const waiting = { target_sha: preview.target_sha, stage: 'resolve', action: 'restart', cancellable: true }
  const state = { current: 'conflict', overrides: { unfinished_update: waiting } }
  await mockPlatform(page, state)
  let cancelled = false
  await page.route('**/api/platform/unfinished-update', route => {
    cancelled = route.request().method() === 'DELETE'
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

test('a rolled-back apply leaves the Updates row with a repair action and its reported reason', async ({ page }) => {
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
        error: 'Checks failed on the merged version.',
      }),
    })
  })

  const review = await openUpdateReview(page)
  await review.getByRole('button', { name: 'Apply update' }).click()

  await expect(review).toHaveCount(0)
  const updates = updatesRow(page)
  const repair = updates.getByText('Update needs repair', { exact: true })
  await expect(repair).toBeVisible()
  await expect(repair).toBeFocused()
  await expect(updates.getByText('The update needs attention before you try again.')).toBeVisible()
  await expect(updates.getByRole('button', { name: 'Ask Möbius', exact: true })).toBeEnabled()
  // A rolled-back update is repaired, not blindly offered again.
  await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toHaveCount(0)
  // What the attempt reported stays readable behind the plain reason.
  const reason = updates.getByText('Checks failed on the merged version.', { exact: true })
  await expect(reason).toBeHidden()
  await updates.getByText('Failure details', { exact: true }).click()
  await expect(reason).toBeVisible()
  expect(state.unexpectedMutations).toEqual([])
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
  // The accepted result itself is the evidence: unreadable status afterwards
  // neither hides the restart step nor reverts to the update just applied.
  const updates = updatesRow(page)
  const ready = updates.getByText('Ready to restart', { exact: true })
  await expect(ready).toBeVisible()
  await expect(ready).toBeFocused()
  await expect(updates.getByRole('button', { name: 'Restart to finish' })).toBeEnabled()
  await expect(updates.getByText('Update status unavailable', { exact: true })).toHaveCount(0)
  await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toHaveCount(0)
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

  await expect(review).toHaveCount(0)
  const updates = updatesRow(page)
  const blocked = updates.getByText('Update blocked', { exact: true })
  await expect(blocked).toBeVisible()
  await expect(blocked).toBeFocused()
  await expect(updates.getByText('Update status unavailable', { exact: true })).toHaveCount(0)
  // The row's conflict action finishes the update (#1395).
  await expect(updates.getByRole('button', { name: 'Finish update', exact: true })).toBeEnabled()
  await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toHaveCount(0)
  expect(state.unexpectedMutations).toEqual([])
})

test('a rollback result keeps an explicit repair action when status reads fail', async ({ page }) => {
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

  await expect(review).toHaveCount(0)
  const updates = updatesRow(page)
  const repair = updates.getByText('Update needs repair', { exact: true })
  await expect(repair).toBeVisible()
  await expect(repair).toBeFocused()
  await expect(updates.getByText('Update status unavailable', { exact: true })).toHaveCount(0)
  await expect(updates.getByText('The update needs attention before you try again.')).toBeVisible()
  await expect(updates.getByRole('button', { name: 'Ask Möbius', exact: true })).toBeEnabled()
  await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toHaveCount(0)
  expect(state.unexpectedMutations).toEqual([])
})

for (const [label, body] of [
  ['malformed', '{'],
  ['missing state', '{}'],
  ['unknown state', JSON.stringify({ state: 'future_state' })],
]) {
  test(`${label} successful apply results route the Updates row to repair`, async ({ page }) => {
    const state = { current: 'available' }
    await mockPlatform(page, state)
    await page.route('**/api/platform/apply', route => route.fulfill({
      status: 200,
      contentType: 'application/json',
      body,
    }))

    const review = await openUpdateReview(page)
    await review.getByRole('button', { name: 'Apply update' }).click()
    await expect(review).toHaveCount(0)
    const updates = updatesRow(page)
    await expect(updates.getByText('The update needs attention before you try again.')).toBeVisible()
    await expect(updates.getByRole('button', { name: 'Ask Möbius', exact: true })).toBeEnabled()
    // Focus stays in the row that now owns the outcome.
    await expect(updates.locator(':focus')).toHaveCount(1)
    // An outcome nobody confirmed offers neither a restart nor a second Apply.
    await expect(updates.getByRole('button', { name: 'Restart to finish' })).toHaveCount(0)
    await expect(updates.getByRole('button', { name: 'Review update', exact: true })).toHaveCount(0)
    const failure = updates.getByText('The update returned an unexpected result. Check its status before trying again.', { exact: true })
    await expect(failure).toBeHidden()
    await updates.getByText('Failure details', { exact: true }).click()
    await expect(failure).toBeVisible()
    expect(state.unexpectedMutations).toEqual([])
  })
}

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
  // The dialog closes first; the plan is sent after a health check.
  await expect.poll(() => submitted).toEqual({ plan_id: installed.plan_id, current_sha: installed.current_sha,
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
