import test from 'node:test'
import assert from 'node:assert/strict'
import { mountedShell } from './mountedShellHarness.js'

const shell = await mountedShell(() => 'embedModelRecovery.fixture.jsx', 'embedded chat model recovery')

test('a retained chat with picker off can confirm its provider model and retry', { skip: shell.skip }, async t => {
  const page = await shell.browser.newPage()
  t.after(() => page.close())
  const provider = 'app-7'
  const model = { id: 'ft-base', label: 'Base', model_installation: 'current' }
  const chat = {
    id: 'retained', provider, agent_settings_json: { model: model.id },
    effective_agent_settings: { model: null }, has_assistant_turns: true,
    messages: [{ id: 'reply', role: 'assistant', ts: Date.now(), blocks: [{ type: 'text', content: 'Ready to continue.' }] }],
    runtime_revision: 1, offset: 0, total: 1, running: false, pending_messages: [],
  }
  const sends = []
  let choice
  let refuseSave = true
  await page.route(shell.origin + '/api/**', route => {
    const req = route.request()
    const path = new URL(req.url()).pathname
    const reply = (json, status = 200) => route.fulfill({ json, status })
    if (path === '/api/ready') return reply({ ready: true, boot_id: 'test' })
    if (path === '/api/app-chat-embeds/session') return reply({
      chat_id: chat.id, instance_id: 'embedded', token: 'fixture', role: 'participant',
      operations: ['chat:read', 'chat:send', 'chat:settings', 'models:read'],
    })
    if (path === '/api/models') return reply({ providers: {
      [provider]: [model], codex: [{ id: 'other', label: 'Other model' }],
    } })
    if (path === '/api/owner/model-prefs') return reply({ hidden_ids: [], recent_ids: [] })
    if (path === '/api/auth/providers/status') return reply({
      [provider]: { name: 'Tuning Lab', configured: true }, codex: { configured: true },
    })
    if (path === '/api/chats/retained' && req.method() === 'PATCH') {
      if (refuseSave) return reply({ detail: 'Save failed' }, 503)
      choice = req.postDataJSON()
      return reply({ ...choice, effective: { model: model.id } })
    }
    if (path === '/api/chats/retained/messages') {
      const body = req.postDataJSON()
      sends.push(body.content)
      if (!choice) return reply({ detail: {
        code: 'model_selection_required', message: 'Choose a model before sending this chat.',
      } }, 409)
      return reply({ status: 'started', message: { ...body, role: 'user', ts: Date.now() } }, 202)
    }
    if (path.endsWith('/stream')) return route.fulfill({ status: 204 })
    if (path.endsWith('/activity')) return reply({ events: [], next_before: null })
    if (path === '/api/chats/retained' || path.endsWith('/runtime')) return reply(chat)
    return reply({})
  })
  await page.goto(shell.origin + '/shell/')
  const plus = page.locator('.chat__plus')
  const rows = page.locator('.csp-row__model-button')
  const input = page.locator('.cm-content[contenteditable=true]')
  const send = page.locator('.chat__send')
  const draft = 'Continue the example.'
  await page.getByText('Ready to continue.').waitFor()
  const menu = page.locator('.composer-popover')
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
  assert.equal(choice, undefined)
  await page.keyboard.press('Escape')
  await checkOrdinaryMenu()
  assert.equal(await input.innerText(), draft)

  await send.click()
  await rows.click()
  await menu.getByText('Could not save. Try again.').waitFor()
  assert.equal(choice, undefined)
  refuseSave = false
  await rows.click()
  await menu.waitFor({ state: 'hidden' })
  assert.equal(choice.provider, provider)
  assert.equal(choice.agent_settings_json.model, model.id)
  assert.equal(choice.expected_model_installation, model.model_installation)
  assert.deepEqual(sends, [draft, draft])
  assert.equal(await input.innerText(), draft)
  await checkOrdinaryMenu()
  const accepted = page.waitForResponse(r => r.url().endsWith('/messages') && r.status() === 202)
  await send.click()
  await accepted
  assert.deepEqual(sends, [draft, draft, draft])
})
