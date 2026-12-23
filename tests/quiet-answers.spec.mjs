import { expectComposerValue } from './_composer.mjs'
/* Saved close answers never manufacture a model turn or disturb owner intent. */
import { test, expect, serveRecoveryBuild } from './_recoveryBrowser.mjs'
import { installMockProviderUsage, runtimeSnapshot, mockDeliveryReady } from './_chatTestPrerequisites.mjs'
import { disconnectDelivery } from './_connectivity.mjs'

const BASE = process.env.MOBIUS_URL || process.env.API_BASE_URL || 'http://localhost:8001'
const CHAT = process.env.MOBIUS_RECOVERY_CHAT_ID || 'ffffffff-1111-4222-8333-444444444444'
const path = `/api/chats/${CHAT}`
const question = 'Would you like another explanation?'
const draft = 'Keep this unrelated draft'

async function mount(page, { reject = false, acknowledgement = 'response', restart = null, pauseMessage = false } = {}) {
  page.on('console', msg => { if (msg.type() === 'error') console.error('Fixture console:', msg.text()) })
  page.on('requestfailed', req => console.error('Fixture request failed:', req.url(), req.failure()))
  page.on('pageerror', error => console.error('Fixture page error:', error.message))
  await page.setViewportSize({ width: Number(process.env.MOBIUS_RECOVERY_WIDTH || 1512), height: 911 })
  const block = { type: 'question', question_id: 'quiet-fixture', response_mode: 'continuation', questions: [
    { id: 'help', header: 'Next step', question, options: [
      { id: '0', label: 'No thanks', description: 'Save this answer without another reply.', on_answer: 'close' },
      { id: '1', label: 'Yes please', description: 'Continue with more detail.' },
    ] },
  ] }
  const restartVersion = restart?.version ?? 2
  const restartStatus = restart?.status ?? 'awaiting_owner'
  if (restart) {
    block.question_id = 'restart-fixture'
    block.questions = [{ id: 'restart', header: 'Restart', question, options: [
      { id: 'restart-option', label: 'Restart now', description: 'Load the tested changes.' },
      ...(restartVersion === 1 ? [{ id: 'defer-option', label: 'Not now', description: 'Wait for a later approved restart.' }] : []),
    ] }]
    block.platform_action = { type: 'restart', version: restartVersion, status: restartStatus,
      restart_option_id: 'restart-option',
      ...(restartVersion === 1 ? { cancel_option_id: 'defer-option' } : {}),
      action_id: 'platform-restart:fixture' }
  }
  const messages = [{ role: 'user', content: 'Original A', ts: 1788800000100 },
    { role: 'assistant', id: 'assistant-a', ts: 1788800000200, blocks: [
      { type: 'text', content: 'Here is the completed explanation.\n\n' + 'A stable answer. '.repeat(70) }, block,
    ] }]
  const unansweredMessages = structuredClone(messages)
  let answerWrites = 0
  const pendingMessages = []
  const attempts = []
  const mutations = []
  let releaseMessage
  const messageGate = pauseMessage ? new Promise(resolve => { releaseMessage = resolve }) : null
  let streams = 0
  const detail = () => {
    const awaitingReplay = acknowledgement === 'replay' && attempts.length === 1
    const answered = restartStatus !== 'awaiting_owner' || (block.answers && !awaitingReplay)
    return { id: CHAT, title: 'Quiet answer fixture', provider: 'codex',
      messages: awaitingReplay ? unansweredMessages : messages,
      total: messages.length, offset: 0,
      ...runtimeSnapshot({
        pending_messages: pendingMessages,
        pending_question_id: answered ? null : block.question_id,
      }),
      agent_settings_json: { model: 'gpt-6-astra' }, effective: { model: 'gpt-6-astra' },
      active_goal_objective: null, recovery_run_id: null, active_assistant_message_id: null,
      updated_at: '2026-09-09T02:00:00Z' }
  }
  await page.route('**/api/**', async route => {
    const req = route.request(), url = new URL(req.url())
    if (!['GET', 'HEAD'].includes(req.method())) mutations.push({ method: req.method(), path: url.pathname })
    if (url.pathname === `${path}/messages` && req.method() === 'POST') {
      const body = req.postDataJSON(); attempts.push(body)
      if (!body.answers) {
        if (messageGate) await messageGate
        const pending = { role: 'user', content: body.content, cid: body.cid, ts: Date.now() }
        if (!pendingMessages.some(row => row.cid === body.cid)) pendingMessages.push(pending)
        return route.fulfill({ status: 202, json: { status: 'queued', pending_message: pending, position: pendingMessages.length } })
      }
      if (reject && attempts.length === 1) return route.fulfill({ status: 409, json: {
        detail: 'This question is the only next step for an unfinished Goal.' } })
      if (!block.answers) answerWrites++
      block.answers = body.answers
      const closesWithoutReply = body.selected_options?.help?.[0] === '0'
      block.answer_turn = closesWithoutReply ? 'none' : 'new'
      if (acknowledgement !== 'response' && attempts.length === 1) return route.fulfill({ status: 503, json: { detail: 'Acknowledgement unavailable; your choice remains retryable.' } })
      return route.fulfill({ status: 200, json: { status: closesWithoutReply ? 'answered' : 'started', answer_turn: block.answer_turn, running: !closesWithoutReply, answers: block.answers, selected_options: body.selected_options } })
    }
    if (!['GET', 'HEAD'].includes(req.method())) {
      if (url.pathname.includes('upload')) return route.fulfill({ json: [{
        name: 'draft-note.txt', filename: 'draft-note.txt', size: 16,
        mime_type: 'text/plain', url: `${path}/uploads/draft-note.txt` }] })
      return route.fulfill({ json: {} }) // No fixture mutation reaches live data.
    }
    if (url.pathname === path || url.pathname === `${path}/runtime`) return route.fulfill({ json: detail() })
    // The fixture chat exists only here, so the real backend would 404 the
    // picker's limit read and fail the attachment before upload.
    if (url.pathname === `${path}/upload-limits`) return route.fulfill({ json: { max_bytes: 50 * 1024 * 1024 } })
    if (url.pathname === `${path}/stream`) { streams++; return route.fulfill({ status: 204, body: '' }) }
    if (url.pathname === '/api/chats') return route.fulfill({ json: [detail()] })
    return route.continue()
  })
  await mockDeliveryReady(page)
  // The generic fixture route is intentionally broad. Register the shared
  // provider boundary after it so Playwright's LIFO dispatch handles the
  // configured Codex chat without probing the disconnected backend.
  await installMockProviderUsage(page)
  await serveRecoveryBuild(page)
  await page.addInitScript(() => sessionStorage.setItem('mobius:visual-content-only', '1'))
  await page.goto(`${BASE}/shell/?chat=${CHAT}`, { waitUntil: 'domcontentloaded' })
  const surface = page.locator('[data-chat-surface="painted"]')
  const card = surface.locator('.qcard')
  await expect(card.getByText(question, { exact: true })).toBeVisible({ timeout: 15000 })
  const composer = surface.getByRole('textbox', { name: 'Message Möbius…' })
  await composer.fill(draft)
  // The composer's picker, not the question card's own answer picker.
  await surface.locator('form.chat__form input[data-attach="composer"]').setInputFiles({ name: 'draft-note.txt', mimeType: 'text/plain', buffer: Buffer.from('draft attachment') })
  const attachment = surface.getByRole('button', { name: 'Remove draft-note.txt' })
  await expect(attachment).toBeVisible()
  return { surface, card, composer, attachment, attempts, mutations, answerWrites: () => answerWrites, releaseMessage: () => releaseMessage?.(), streams: () => streams }
}

test('quiet acknowledgement preserves draft and attachment without starting a stream', async ({ page }) => {
  const f = await mount(page)
  await f.card.getByRole('radio', { name: /No thanks/ }).click()
  const beforeStreams = f.streams()
  await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
  await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible()
  expect(f.attempts).toHaveLength(1)
  expect(f.attempts[0].selected_options).toEqual({ help: ['0'] })
  expect(f.streams()).toBe(beforeStreams)
  await expectComposerValue(f.composer, draft)
  await expect(f.attachment).toBeVisible()
  await expect(f.surface.getByText('continue', { exact: true })).toHaveCount(0)
})

test('quiet rejection keeps selected choice and draft retryable with its explanation', async ({ page }) => {
  const f = await mount(page, { reject: true })
  await f.card.getByRole('radio', { name: /No thanks/ }).click()
  await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
  await expect(f.card.getByRole('status')).toContainText('unfinished Goal')
  await expectComposerValue(f.composer, draft)
  await expect(f.attachment).toBeVisible()
  await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
  await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible()
  expect(f.attempts).toHaveLength(2)
  expect(f.attempts[1].selected_options).toEqual({ help: ['0'] })
})

for (const acknowledgement of ['detail', 'replay']) {
  test(`lost quiet acknowledgement settles through ${acknowledgement} without repeating its effect`, async ({ page }) => {
    const f = await mount(page, { acknowledgement })
    await f.card.getByRole('radio', { name: /No thanks/ }).click()
    await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
    // The replay case deliberately withholds the saved answer from detail
    // until the second POST. Otherwise detail is authoritative and may settle
    // the answer before a retry; making both race for a required second POST
    // tests scheduling, not preservation or exactly-once effects.
    // The interactive answer went out and its acknowledgement was lost; only
    // then does delivery retry, on a genuine offline -> online readiness edge.
    await expect.poll(() => f.attempts.length).toBe(1)
    const network = await disconnectDelivery(page)
    await network.reconnect()
    if (acknowledgement === 'replay') {
      await expect.poll(() => f.attempts.length).toBe(2)
    }
    // Settling runs a chain (online edge, readiness, reconcile, read or replay)
    // with no fixed latency; assert the outcome with room, not its timing.
    await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible({ timeout: 15000 })
    expect(f.attempts.length).toBeGreaterThanOrEqual(1)
    for (const attempt of f.attempts) expect(attempt).toEqual(f.attempts[0])
    expect(f.answerWrites()).toBe(1)
    await expectComposerValue(f.composer, draft)
    await expect(f.attachment).toBeVisible()
  })
}

// Restarts are owner requests now (#2579): a transcript Restart card is legacy
// history that migration 0134 closed, and the shell renders every one
// read-only (questionCardOpen). These cards are saved still offering
// "Restart now" and the fixture's server still names them the chat's pending
// question, the worst case: no press, key or typed text on the card may
// settle a restart, and the owner's draft is untouched.
for (const restartVersion of [1, 2]) {
  test(`a legacy Restart v${restartVersion} card saved open offers no restart authority and keeps the draft`, async ({ page }) => {
    const f = await mount(page, { restart: { version: restartVersion } })
    const beforeStreams = f.streams()
    const restartNow = f.card.getByRole('radio', { name: /Restart now/ })
    await expect(restartNow).toHaveAttribute('aria-disabled', 'true')
    // v1 saved Restart now and Not now; v2 shows only its restart option.
    await expect(f.card.getByRole('radio')).toHaveCount(restartVersion === 1 ? 2 : 1)
    for (const option of await f.card.getByRole('radio').all()) {
      await expect(option).toHaveAttribute('aria-disabled', 'true')
      await expect(option).toHaveAttribute('aria-checked', 'false')
    }
    await expect(f.card.getByRole('textbox')).toHaveCount(0)
    await expect(f.card.getByRole('button', { name: /^(Submit|Continue)$/ })).toHaveCount(0)
    // Deliver the click and keys straight to the option, past Playwright's
    // actionability checks: the card itself must refuse them. The option takes
    // no focus, so locator.press() would type into the composer instead.
    await restartNow.dispatchEvent('click')
    await restartNow.dispatchEvent('keydown', { key: 'Enter' })
    await restartNow.dispatchEvent('keydown', { key: ' ' })
    await expect(restartNow).toHaveAttribute('aria-checked', 'false')
    await expect(f.card.getByRole('button', { name: /^(Submit|Continue)$/ })).toHaveCount(0)
    await expect(f.card.getByText('Restart requested')).toHaveCount(0)
    expect(f.attempts).toHaveLength(0)
    expect(f.streams()).toBe(beforeStreams)
    await expectComposerValue(f.composer, draft)
    await expect(f.attachment).toBeVisible()
  })
}

test('writing Restart now does not grant option authority', async ({ page }) => {
  // As migration 0134 leaves such a card: expired, and no longer the chat's
  // pending question, so the composer offers Send. The card has nowhere to
  // write an answer; words typed in the composer are an ordinary message.
  const f = await mount(page, { restart: { status: 'expired' } })
  await expect(f.card.getByRole('radio')).toHaveCount(0)
  await expect(f.card.getByRole('textbox')).toHaveCount(0)
  // Remove the draft attachment so the send is the typed words alone.
  await f.attachment.click()
  await f.composer.fill('Restart now')
  await f.surface.getByRole('button', { name: 'Send', exact: true }).click()
  await expect.poll(() => f.attempts.length).toBe(1)
  expect(f.attempts[0].content).toBe('Restart now')
  expect(f.attempts[0].answers).toBeUndefined()
  expect(f.attempts[0].selected_options).toBeUndefined()
  await expect(f.card.getByRole('status')).toContainText('Restart request closed')
})

test('a legacy deferred Restart receipt remains settled without reviving its removed option', async ({ page }) => {
  const f = await mount(page, { restart: { version: 1, status: 'deferred' } })
  await expect(f.card.getByRole('status')).toContainText('Waiting for a later restart')
  await expect(f.card.getByRole('radio')).toHaveCount(0)
  await expect(f.card.getByRole('button', { name: 'Continue', exact: true })).toHaveCount(0)
  expect(f.attempts).toHaveLength(0)
  await expectComposerValue(f.composer, draft)
  await expect(f.attachment).toBeVisible()
})

test('independent activation settles a Restart card without fabricating an owner answer', async ({ page }) => {
  const f = await mount(page, { restart: { status: 'activated' } })
  await expect(f.card.getByRole('status')).toContainText('Möbius restarted')
  await expect(f.card.locator('[aria-checked="true"]')).toHaveCount(0)
  await expect(f.card.getByRole('button', { name: 'Continue', exact: true })).toHaveCount(0)
  expect(f.attempts).toHaveLength(0)
  await expectComposerValue(f.composer, draft)
  await expect(f.attachment).toBeVisible()
})

async function disconnectAnswerDelivery(page) {
  const network = await disconnectDelivery(page, {
    alsoAbort: request => request.method() === 'POST'
      && new URL(request.url()).pathname === `${path}/messages`,
  })
  await expect(network.status).toBeVisible()
  const box = await network.status.boundingBox()
  expect(box.x).toBeGreaterThanOrEqual(0)
  expect(box.y).toBeGreaterThanOrEqual(0)
  expect(box.x + box.width).toBeLessThanOrEqual(page.viewportSize().width)
  return { attempts: network.aborted, reconnect: network.reconnect }
}

test('known-offline fresh send stays in its local queue without POST or transcript movement', async ({ page }) => {
  const f = await mount(page)
  await f.card.getByRole('radio', { name: /No thanks/ }).click()
  await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
  await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible()
  await f.attachment.click()
  const marker = 'OFFLINE-QUEUED-FOLLOWUP'
  await f.composer.focus()
  await f.composer.fill(marker)
  await expectComposerValue(f.composer, marker)
  const network = await disconnectAnswerDelivery(page)
  await page.evaluate(marker => {
    window.__offlineTrace = []
    const sample = () => {
      // Exclude the inert offscreen restoration/measurement copy; only the
      // painted chat is a user-visible transcript/queue.
      const surface = document.querySelector('[data-chat-surface="painted"]')
      const users = [...(surface?.querySelectorAll('.chat__msg--user') || [])].filter(e => e.textContent.includes(marker))
      const queued = [...(surface?.querySelectorAll('.queued__row') || [])].filter(e => e.textContent.includes(marker))
      window.__offlineTrace.push({ users: users.length, queued: queued.length })
    }
    window.__offlineObserver = new MutationObserver(sample)
    window.__offlineObserver.observe(document.body, { childList: true, subtree: true, attributes: true })
    sample()
  }, marker)
  const readingTop = await f.card.evaluate(element => element.getBoundingClientRect().top)
  await f.surface.getByRole('button', { name: 'Send', exact: true }).click()
  const row = f.surface.locator('.queued__row').filter({ hasText: marker })
  await expect(row).toBeVisible()
  await expectComposerValue(f.composer, '')
  const queuedTop = await f.card.evaluate(element => element.getBoundingClientRect().top)
  expect(Math.abs(queuedTop - readingTop)).toBeLessThanOrEqual(2)
  expect(network.attempts()).toBe(0)
  // A focus/runtime reconciliation must not mistake a local outbox row for a
  // server row that disappeared. Reconnect then acknowledges that same cid.
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(row).toBeVisible()
  await network.reconnect()
  await expect.poll(() => f.attempts.length).toBe(2)
  await expect(row).toBeVisible()
  const trace = await page.evaluate(() => {
    window.__offlineObserver.disconnect()
    return window.__offlineTrace
  })
  console.log('OFFLINE_PRESENTATION_TRACE', JSON.stringify(trace.filter((frame,i) => i === 0 || JSON.stringify(frame) !== JSON.stringify(trace[i-1]))))
  expect(trace.some(frame => frame.users > 0)).toBe(false)
  const firstQueued = trace.findIndex(frame => frame.queued === 1)
  expect(firstQueued).toBeGreaterThanOrEqual(0)
  expect(trace.slice(firstQueued).every(frame => frame.queued === 1)).toBe(true)
  expect(f.attempts[1].cid).toBeTruthy()
})

for (const mode of ['quiet', 'reply']) {
  test(`${mode} answer queues on its card offline, then confirms without touching the draft`, async ({ page }) => {
    const f = await mount(page)
    const network = await disconnectAnswerDelivery(page)
    await f.card.getByRole('radio', { name: mode === 'quiet' ? /No thanks/ : /Yes please/ }).click()
    await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
    await expect(f.card.getByRole('button', { name: 'Queued on this device' })).toBeDisabled()
    await expect(f.card.getByRole('status')).toContainText('saved here')
    expect(network.attempts()).toBe(0)
    expect(f.attempts).toHaveLength(0)
    await expect(f.surface.locator('.queued__row')).toHaveCount(0)
    await expect(f.surface.getByText('continue', { exact: true })).toHaveCount(0)
    await expectComposerValue(f.composer, draft)
    await expect(f.attachment).toBeVisible()
    if (mode === 'quiet') {
      // Durable local answer ownership survives a document replacement; it is
      // not a submitted flag trapped in the old QuestionCard instance.
      await page.reload({ waitUntil: 'domcontentloaded' })
      await expect(f.card.getByRole('button', { name: 'Queued on this device' })).toBeDisabled()
      await expect(f.card.getByRole('radio', { name: /No thanks/ })).toHaveAttribute('aria-checked', 'true')
      expect(f.attempts).toHaveLength(0)
    }
    await network.reconnect()
    await expect.poll(() => f.attempts.length).toBe(1)
    await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeDisabled()
    await expectComposerValue(f.composer, draft)
    await expect(f.attachment).toBeVisible()
  })
}

test('a follow-up can queue behind a locally saved answer without clearing its barrier', async ({ page }) => {
  const f = await mount(page)
  const network = await disconnectAnswerDelivery(page)
  await f.card.getByRole('radio', { name: /Yes please/ }).click()
  await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
  await expect(f.card.getByRole('button', { name: 'Queued on this device' })).toBeDisabled()
  await f.attachment.click()
  await f.composer.focus()
  await f.composer.fill('FOLLOWUP-B-AFTER-LOCAL-ANSWER')
  await expectComposerValue(f.composer, 'FOLLOWUP-B-AFTER-LOCAL-ANSWER')
  await f.surface.getByRole('button', { name: 'Send', exact: true }).click()
  await expect(f.surface.locator('.queued__row')).toContainText('FOLLOWUP-B-AFTER-LOCAL-ANSWER')
  await expect(f.card.getByRole('button', { name: 'Queued on this device' })).toBeDisabled()
  expect(network.attempts()).toBe(0)
  expect(f.attempts).toHaveLength(0)
  await network.reconnect()
  await expect.poll(() => f.attempts.length).toBe(2)
  expect(f.attempts[0].answers).toEqual({ [question]: 'Yes please' })
  expect(f.attempts[1].content).toBe('FOLLOWUP-B-AFTER-LOCAL-ANSWER')
  await expect(f.surface.locator('.queued__row')).toContainText('FOLLOWUP-B-AFTER-LOCAL-ANSWER')
})


for (const action of ['edit', 'cancel']) {
  test(`a never-dispatched local message can ${action} offline without a server mutation`, async ({ page }) => {
    const f = await mount(page)
    await f.card.getByRole('radio', { name: /No thanks/ }).click()
    await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
    await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible()
    const marker = 'LOCAL-CONTROL-MESSAGE'
    await f.composer.focus()
    await f.composer.fill(marker)
    const network = await disconnectAnswerDelivery(page)
    await f.surface.getByRole('button', { name: 'Send', exact: true }).click()
    const row = f.surface.locator('.queued__row')
    await expect(row).toHaveCount(1)
    if (action === 'edit') {
      // The pencil opens the queued message in the chat box.
      await row.getByRole('button', { name: 'Edit queued message' }).click()
      await expectComposerValue(f.composer, marker)
      await f.composer.fill('REVISED-LOCAL-MESSAGE')
      await f.surface.getByRole('button', { name: 'Save queued message' }).click()
      await expect(row).toContainText('REVISED-LOCAL-MESSAGE')
      await expect(f.surface.getByRole('button', { name: 'Save queued message' })).toHaveCount(0)
    } else {
      await row.getByRole('button', { name: 'Cancel queued message' }).click()
      await row.getByRole('button', { name: 'Confirm cancel queued message' }).click()
      await expect(row).toHaveCount(0)
    }
    expect(network.attempts()).toBe(0)
    expect(f.mutations.some(request => request.path.includes('/pending/'))).toBe(false)
    await page.reload({ waitUntil: 'domcontentloaded' })
    await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible()
    if (action === 'edit') await expect(row).toContainText('REVISED-LOCAL-MESSAGE')
    else await expect(row).toHaveCount(0)
    await network.reconnect()
    if (action === 'edit') {
      await expect.poll(() => f.attempts.length).toBe(2)
      expect(f.attempts[1].content).toBe('REVISED-LOCAL-MESSAGE')
      expect(f.attempts[1].attachments).toHaveLength(1)
    } else {
      await expect(page.locator('.shell__connection-status')).toHaveCount(0)
      expect(f.attempts).toHaveLength(1)
      await expect(row).toHaveCount(0)
    }
  })
}


test('cancellation cannot overtake a claimed background delivery', async ({ page }) => {
  const f = await mount(page, { pauseMessage: true })
  try {
    await f.card.getByRole('radio', { name: /No thanks/ }).click()
    await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
    await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible()
    await f.composer.focus()
    await f.composer.fill('DELIVERY-IN-FLIGHT')
    const network = await disconnectAnswerDelivery(page)
    await f.surface.getByRole('button', { name: 'Send', exact: true }).click()
    const row = f.surface.locator('.queued__row')
    await expect(row).toHaveCount(1)
    await network.reconnect()
    await expect.poll(() => f.attempts.length).toBe(2)
    await row.getByRole('button', { name: 'Cancel queued message' }).click()
    await row.getByRole('button', { name: 'Confirm cancel queued message' }).click()
    await expect(f.surface.getByText('Delivery is not confirmed yet. Try cancelling after delivery is confirmed.')).toBeVisible()
    expect(f.mutations.some(request => request.method === 'DELETE')).toBe(false)
    await expect(row).toHaveCount(1)
    f.releaseMessage()
    await expect(row).toContainText('DELIVERY-IN-FLIGHT')
  } finally { f.releaseMessage() }
})


for (const action of ['edit', 'cancel']) {
  test(`a busy replay owner prevents ${action} from racing a server-confirmed queue row`, async ({ page }) => {
    const f = await mount(page)
    await f.card.getByRole('radio', { name: /No thanks/ }).click()
    await f.card.getByRole('button', { name: 'Submit', exact: true }).click()
    await expect(f.card.getByRole('button', { name: 'Submitted', exact: true })).toBeVisible()
    await f.composer.focus()
    await f.composer.fill('CONFIRMED-QUEUE-MESSAGE')
    await f.surface.getByRole('button', { name: 'Send', exact: true }).click()
    const row = f.surface.locator('.queued__row')
    await expect(row).toHaveCount(1)
    await expect.poll(() => f.attempts.length).toBe(2)
    // Model an older tab which has captured a body while holding the existing
    // replay lock. Even canonical serverTs is not permission to overtake it.
    await page.evaluate(() => new Promise(resolve => {
      navigator.locks.request('mobius-chat-outbox', () => new Promise(release => {
        window.releaseFixtureReplayLock = release
        resolve()
      }))
    }))
    try {
      if (action === 'edit') {
        // The edit stays in the chat box while delivery is confirmed.
        await row.getByRole('button', { name: 'Edit queued message' }).click()
        await f.composer.fill('UNCONFIRMED-EDIT')
        await f.surface.getByRole('button', { name: 'Save queued message' }).click()
        await expect(f.surface.locator('.chat__history-strip'))
          .toContainText('Delivery is being confirmed. Your edit is kept here.')
        await expectComposerValue(f.composer, 'UNCONFIRMED-EDIT')
        await expect(row).toContainText('CONFIRMED-QUEUE-MESSAGE')
      } else {
        await row.getByRole('button', { name: 'Cancel queued message' }).click()
        await row.getByRole('button', { name: 'Confirm cancel queued message' }).click()
        await expect(f.surface.getByText('Delivery is not confirmed yet. Try cancelling after delivery is confirmed.')).toBeVisible()
      }
      expect(f.mutations.some(request => request.path.includes('/pending/'))).toBe(false)
      await expect(row).toHaveCount(1)
    } finally { await page.evaluate(() => window.releaseFixtureReplayLock()) }
  })
}
