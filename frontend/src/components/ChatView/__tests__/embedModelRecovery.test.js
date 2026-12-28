import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'embedModelRecovery.fixture.jsx', 'embedded chat model recovery')

const provider = 'app-7'
const model = { id: 'ft-base', label: 'Base', model_installation: 'current' }

async function openChat(t, {
  savedModel = model.id, models = [model], hiddenIds = [], held = false, allowSettings = true,
  picker = false, locked = true, lifecycle = false,
} = {}) {
  const page = await shell.browser.newPage()
  t.after(() => page.close())
  const chat = {
    id: 'retained', provider, provider_switch_locked: locked,
    agent_settings_json: { model: savedModel },
    effective_agent_settings: { model: null }, has_assistant_turns: true,
    messages: [{ id: 'reply', role: 'assistant', ts: Date.now(), blocks: [{ type: 'text', content: 'Ready to continue.' }] }],
    runtime_revision: 1, offset: 0, total: 1, running: false,
    pending_revision: 1, pending_messages: held
      ? [{ role: 'user', cid: 'held-1', content: 'Compare the results.', ts: Date.now(), held: true }]
      : [],
  }
  const sends = []
  const state = { refuseSave: true, prefWrites: 0 }
  const operations = ['chat:read', 'chat:send', 'models:read']
  if (allowSettings) operations.push('chat:settings')
  if (lifecycle) operations.push('chat:lifecycle')
  await page.route(shell.origin + '/api/**', route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const reply = (json, status = 200) => route.fulfill({ json, status })
    if (path === '/api/ready') return reply({ ready: true, boot_id: 'test' })
    if (path === '/api/app-chat-embeds/session') return reply({
      chat_id: chat.id, instance_id: 'embedded', token: 'fixture', role: 'participant',
      operations,
    })
    if (path === '/api/models') return reply({ providers: {
      [provider]: models, codex: [{ id: 'other', label: 'Other model' }],
    } })
    if (path === '/api/owner/model-prefs') {
      if (req.method() !== 'GET') state.prefWrites++
      return reply({ hidden_ids: hiddenIds, recent_ids: [] })
    }
    if (path === '/api/auth/providers/status') return reply({
      [provider]: { name: 'Tuning Lab', configured: true }, codex: { configured: true },
    })
    if (path === '/api/chats/retained' && req.method() === 'PATCH') {
      if (state.refuseSave) return reply({ detail: 'Save failed' }, 503)
      state.choice = req.postDataJSON()
      return reply({ ...state.choice, effective: { model: state.choice.agent_settings_json.model } })
    }
    if (path === '/api/chats/retained/provider-switch') {
      if (!lifecycle) return reply({ detail: 'Handoff not permitted' }, 403)
      state.choice = req.postDataJSON()
      chat.provider = state.choice.provider
      chat.agent_settings_json = state.choice.agent_settings_json
      return reply({ protocol: 'provider-switch-v1', ...state.choice, effective: chat.agent_settings_json })
    }
    if (path === '/api/chats/retained/messages') {
      const body = req.postDataJSON()
      sends.push(body.continuation ?? body.content)
      if (!state.choice) return reply({ detail: {
        code: 'model_selection_required', message: 'Choose a model before sending this chat.',
      } }, 409)
      if (body.continuation === 'queue') {
        const [row] = chat.pending_messages
        chat.pending_messages = []
        chat.pending_revision++
        return reply({
          status: 'started',
          message: { ...row, held: false, _consumed_cids: [row.cid], _pending_revision: chat.pending_revision },
        }, 202)
      }
      return reply({ status: 'started', message: { ...body, role: 'user', ts: Date.now() } }, 202)
    }
    if (path.endsWith('/stream')) return route.fulfill({ status: 204 })
    if (path.endsWith('/activity')) return reply({ events: [], next_before: null })
    if (path === '/api/chats/retained' || path.endsWith('/runtime')) return reply(chat)
    return reply({})
  })
  await page.goto(shell.origin + '/shell/' + (picker ? '?picker' : ''))
  const plus = page.locator('.chat__plus')
  const rows = page.locator('button.model-option__button')
  const input = page.locator('.cm-content[contenteditable=true]')
  const send = page.locator('.chat__send')
  await page.getByText('Ready to continue.').waitFor()
  const menu = page.locator('.composer-popover')
  const reveal = menu.getByRole('button', { name: 'Show hidden models' })
  const sendHeld = page.getByRole('button', { name: 'Send queued messages' })
  return { page, menu, plus, rows, input, send, sends, state, reveal, sendHeld }
}

test('a retained chat with picker off can confirm its provider model and retry', { skip: shell.skip }, async t => {
  const { page, menu, plus, rows, input, send, sends, state } = await openChat(t)
  const draft = 'Continue the example.'
  async function checkOrdinaryMenu() {
    await plus.click()
    await menu.waitFor()
    assert.equal(await menu.locator('.composer-popover__section--picker').count(), 0)
    await plus.click()
  }

  await checkOrdinaryMenu()
  await input.click()
  await page.keyboard.type(draft)
  await send.click()
  await rows.first().waitFor()
  assert.equal(await rows.count(), 1)
  assert.match(await rows.innerText(), /Base/)
  assert.equal(await rows.getAttribute('aria-pressed'), 'false')
  assert.equal(state.choice, undefined)
  await page.keyboard.press('Escape')
  await checkOrdinaryMenu()
  assert.equal(await input.innerText(), draft)

  await send.click()
  await rows.click()
  await menu.getByText('Could not save. Try again.').waitFor()
  assert.equal(state.choice, undefined)
  state.refuseSave = false
  await rows.click()
  await menu.waitFor({ state: 'hidden' })
  assert.equal(state.choice.provider, provider)
  assert.equal(state.choice.agent_settings_json.model, model.id)
  assert.equal(state.choice.expected_model_installation, model.model_installation)
  assert.deepEqual(sends, [draft, draft])
  assert.equal(await input.innerText(), draft)
  await checkOrdinaryMenu()
  const accepted = page.waitForResponse(r => r.url().endsWith('/messages') && r.status() === 202)
  await send.click()
  await accepted
  assert.deepEqual(sends, [draft, draft, draft])
})

async function warmPicker(t, options) {
  const models = [model]
  const chat = await openChat(t, { ...options, picker: true, models })
  const { page, menu, plus, rows } = chat
  await plus.click()
  await rows.filter({ hasText: 'Base' }).waitFor()
  await page.keyboard.press('Escape')
  await menu.waitFor({ state: 'hidden' })
  const replacement = { id: 'ft-next', label: 'Next', model_installation: 'replacement' }
  models[0] = replacement
  return { ...chat, replacement }
}

test('a refused send refreshes a warm picker without resending the draft', { skip: shell.skip }, async t => {
  const { page, menu, rows, input, send, sends, state, replacement } = await warmPicker(t)
  const draft = 'Keep this draft.'
  await input.fill(draft)
  await send.click()
  await rows.first().waitFor()
  assert.equal(await rows.count(), 1)
  assert.match(await rows.innerText(), /Next/)
  state.refuseSave = false
  await rows.click()
  await menu.waitFor({ state: 'hidden' })
  assert.equal(state.choice.agent_settings_json.model, replacement.id)
  assert.equal(state.choice.expected_model_installation, replacement.model_installation)
  assert.deepEqual(sends, [draft])
  assert.equal(await input.innerText(), draft)
  const accepted = page.waitForResponse(r => r.url().endsWith('/messages') && r.status() === 202)
  await send.click()
  await accepted
  assert.deepEqual(sends, [draft, draft])
})

test('a warm picker never offers stale choices after a failed recovery read', { skip: shell.skip }, async t => {
  const chat = await warmPicker(t, { held: true })
  const { page, menu, rows, sendHeld, replacement } = chat
  const failRead = route => route.fulfill({ status: 503, json: {} })
  await page.route('**/api/models', failRead)
  await sendHeld.click()
  await menu.getByText('Could not load models.').waitFor()
  assert.equal(await rows.count(), 0)
  await page.unroute('**/api/models', failRead)
  await menu.getByRole('button', { name: 'Retry' }).click()
  await confirmThenResend(chat, replacement, ['queue'])
})

test('a removed model can be replaced without unhiding models in settings', { skip: shell.skip }, async t => {
  const { page, menu, rows, input, send, sends, state, reveal } = await openChat(t, {
    savedModel: 'retired', hiddenIds: [model.id],
  })
  const draft = 'Continue the example.'
  await input.fill(draft)
  await send.click()
  await reveal.waitFor()
  assert.equal(await rows.count(), 0)
  await reveal.click()
  assert.match(await rows.innerText(), /Base/)
  assert.equal(state.choice, undefined)
  await page.keyboard.press('Escape')
  await menu.waitFor({ state: 'hidden' })
  assert.equal(await input.innerText(), draft)

  await send.click()
  await reveal.click()
  state.refuseSave = false
  await rows.click()
  await menu.waitFor({ state: 'hidden' })
  assert.equal(state.choice.provider, provider)
  assert.equal(state.choice.agent_settings_json.model, model.id)
  assert.equal(state.choice.expected_model_installation, model.model_installation)
  assert.equal(state.prefWrites, 0)
  assert.deepEqual(sends, [draft, draft])
  assert.equal(await input.innerText(), draft)
  const accepted = page.waitForResponse(r => r.url().endsWith('/messages') && r.status() === 202)
  await send.click()
  await accepted
  assert.deepEqual(sends, [draft, draft, draft])
})

test('an empty provider offers guidance instead of a dead reveal button', { skip: shell.skip }, async t => {
  const { menu, rows, input, send } = await openChat(t, { models: [] })
  await input.fill('Continue the example.')
  await send.click()
  await menu.getByText('No models available. Open Tuning Lab to add a model.').waitFor()
  assert.equal(await rows.count(), 0)
  assert.equal(await menu.getByRole('button', { name: 'Show hidden models' }).count(), 0)
})

async function confirmThenResend({ menu, rows, sendHeld, sends, state }, choice, attempts) {
  state.refuseSave = false
  await rows.filter({ hasText: choice.label }).click()
  await menu.waitFor({ state: 'hidden' })
  assert.equal(state.choice.provider, provider)
  assert.equal(state.choice.agent_settings_json.model, choice.id)
  assert.equal(state.choice.expected_model_installation, choice.model_installation)
  assert.equal(state.prefWrites, 0)
  assert.deepEqual(sends, attempts)
  assert.equal(await sendHeld.isVisible(), true)
  await sendHeld.click()
  await sendHeld.waitFor({ state: 'hidden' })
  assert.deepEqual(sends, [...attempts, 'queue'])
}

test('confirming a model leaves stopped messages held until an explicit retry', { skip: shell.skip }, async t => {
  const chat = await openChat(t, { held: true })
  await chat.sendHeld.click()
  await chat.rows.click()
  await chat.menu.getByText('Could not save. Try again.').waitFor()
  assert.equal(await chat.sendHeld.isVisible(), true)
  assert.equal(await chat.reveal.count(), 0)
  assert.deepEqual(chat.sends, ['queue'])
  await confirmThenResend(chat, model, ['queue'])
})

test('a locked embed recovers held sends with the picker on without changing the manual menu', { skip: shell.skip }, async t => {
  const chat = await openChat(t, {
    picker: true, held: true, savedModel: 'retired', hiddenIds: [model.id],
  })
  const { page, menu, plus, rows, sendHeld, reveal } = chat
  await sendHeld.click()
  await reveal.click()
  assert.match(await rows.innerText(), /Base/)
  await page.keyboard.press('Escape')
  await menu.waitFor({ state: 'hidden' })

  await plus.click()
  await rows.filter({ hasText: 'Other model' }).waitFor()
  assert.equal(await rows.isDisabled(), true)
  assert.equal(await reveal.count(), 0)
  await page.keyboard.press('Escape')
  await menu.waitFor({ state: 'hidden' })

  await sendHeld.click()
  await reveal.click()
  await confirmThenResend(chat, model, ['queue', 'queue'])
})

for (const picker of [false, true]) {
  test(`held sends need settings permission for recovery (picker: ${picker})`, { skip: shell.skip }, async t => {
    const { page, menu, sends, sendHeld } = await openChat(t, { held: true, picker, allowSettings: false })
    await sendHeld.click()
    await page.getByText(/Your queued messages are unchanged/).first().waitFor()
    assert.equal(await menu.isVisible(), false)
    assert.deepEqual(sends, ['queue'])
  })

  test(`a failed choice does not hide other replacements on reopen (picker: ${picker})`, { skip: shell.skip }, async t => {
    const other = { ...model, id: 'ft-next', label: 'Next' }
    const chat = await openChat(t, {
      picker, held: true, savedModel: 'retired', models: [model, other], hiddenIds: [model.id, other.id],
    })
    const { page, menu, rows, sendHeld, reveal } = chat
    await sendHeld.click()
    await reveal.click()
    await rows.filter({ hasText: 'Base' }).click()
    await menu.getByText('Could not save. Try again.').waitFor()
    assert.equal(await reveal.count(), 0)
    await page.keyboard.press('Escape')
    await menu.waitFor({ state: 'hidden' })

    await sendHeld.click()
    await menu.getByText('Could not save. Try again.').waitFor()
    assert.match(await rows.innerText(), /Base/)
    assert.equal(await rows.isEnabled(), true)
    assert.equal(await reveal.isVisible(), true)
    await reveal.click()
    await confirmThenResend(chat, other, ['queue', 'queue'])
  })
}

const switchable = { picker: true, locked: false, held: true, savedModel: 'retired' }

test('a held send without handoff permission offers only the current provider', { skip: shell.skip }, async t => {
  const chat = await openChat(t, { ...switchable, hiddenIds: [model.id] })
  await chat.sendHeld.click()
  await chat.reveal.click()
  assert.match(await chat.rows.innerText(), /Base/)
  await confirmThenResend(chat, model, ['queue'])
})

test('recovery can reveal hidden choices across permitted providers', { skip: shell.skip }, async t => {
  const chat = await openChat(t, { ...switchable, lifecycle: true, hiddenIds: [model.id, 'other'] })
  await chat.sendHeld.click()
  await chat.reveal.click()
  assert.equal(await chat.rows.count(), 2)
  await confirmThenResend(chat, model, ['queue'])
})

test('an empty provider and no permission to switch leave actionable guidance', { skip: shell.skip }, async t => {
  const { menu, rows, reveal, sendHeld, sends } = await openChat(t, { ...switchable, models: [] })
  await sendHeld.click()
  await menu.getByText('No models available. Open Tuning Lab to add a model.').waitFor()
  assert.equal(await rows.count(), 0)
  assert.equal(await reveal.count(), 0)
  assert.equal(await sendHeld.isVisible(), true)
  assert.deepEqual(sends, ['queue'])
})

test('a permitted handoff needs confirmation and still leaves the queue held', { skip: shell.skip }, async t => {
  const { page, sendHeld, rows, menu, sends, state } = await openChat(t, {
    ...switchable, lifecycle: true, hiddenIds: [model.id],
  })
  await sendHeld.click()
  const other = rows.filter({ hasText: 'Other model' })
  await other.waitFor()
  assert.equal(await other.isEnabled(), true)
  await other.click()
  const confirm = menu.getByRole('button', { name: 'Switch provider' })
  await confirm.waitFor()
  assert.equal(state.choice, undefined)
  await confirm.click()
  await confirm.waitFor({ state: 'hidden' })
  assert.equal(state.choice.provider, 'codex')
  assert.equal(state.choice.agent_settings_json.model, 'other')
  assert.equal(await menu.getByText('Choose a model before sending your message.').count(), 0)
  assert.deepEqual(sends, ['queue'])
  await page.keyboard.press('Escape')
  await sendHeld.click()
  await sendHeld.waitFor({ state: 'hidden' })
  assert.deepEqual(sends, ['queue', 'queue'])
})
