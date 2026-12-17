import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'embedModelRecovery.fixture.jsx', 'embedded chat model recovery')

const provider = 'app-7'
const model = { id: 'ft-base', label: 'Base', model_installation: 'current' }

async function openChat(t, {
  savedModel = model.id, models = [model], hiddenIds = [], held = false, allowSettings = true,
  picker = false, locked = true,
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
  const rows = page.locator('.csp-row__model-button')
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

test('a switchable embed still offers other providers after a held send refusal', { skip: shell.skip }, async t => {
  const { sendHeld, rows } = await openChat(t, { picker: true, locked: false, held: true })
  await sendHeld.click()
  const other = rows.filter({ hasText: 'Other model' })
  await other.waitFor()
  assert.equal(await other.isEnabled(), true)
})
