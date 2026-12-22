/* An old transcript's legacy Restart cards still render through the
   transcript renderer, as history: open when saved, or closed by migration
   0134, a card offers nothing to press or type. */
import { after, afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { h, mount, unmountAll } from './mountedRender.js'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { TEST_MODEL_REGISTRY } from './modelRegistryRender.js'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { default: Message } = await vite.ssrLoadModule('/src/components/ChatView/MsgContent.jsx')
const client = new QueryClient()
client.setQueryData(['models', 'registry'], TEST_MODEL_REGISTRY)
after(() => client.clear())
afterEach(unmountAll)

const prompt = 'Restart Möbius now? This interrupts active turns.'
const restartCard = status => ({
  type: 'question', question_id: `restart-${status}`, response_mode: 'continuation',
  questions: [{ id: 'restart', header: 'Restart Möbius', question: prompt,
    options: [{ id: 'restart-now', label: 'Restart now', on_answer: 'close' }] }],
  platform_action: { type: 'restart', version: 2, action_id: 'platform-restart:x',
    restart_option_id: 'restart-now', wait_id: 'w', status },
})
const show = (block, liveQuestionId) => {
  const msg = { id: `m-${block.question_id}`, role: 'assistant', ts: Date.UTC(2026, 0, 1),
    blocks: [{ type: 'text', content: 'The fix is committed.' }, block] }
  return mount(h(Message, {
    msg, chatId: 'chat', messageKey: msg.id, isLastMsg: true, liveQuestionId,
    onQuestionAnswer: () => assert.fail('a legacy card must not answer'),
  }), { wrap: node => h(QueryClientProvider, { client }, node) })
}
const text = view => view.container.textContent

test('a legacy Restart card renders read-only, even when it was saved open', () => {
  for (const [status, label] of [['awaiting_owner', null], ['expired', /Restart request closed/],
    ['restart_requested', /Restart requested/], ['activated', /Möbius restarted/]]) {
    const view = show(restartCard(status), `restart-${status}`)
    assert.match(text(view), /The fix is committed\./, status)
    assert.match(text(view), /Restart Möbius now\?/, status)
    if (label) assert.match(text(view), label, status)
    assert.equal(view.container.querySelectorAll('textarea').length, 0, status)
    assert.equal(view.container.querySelectorAll('.qcard__submit').length, 0, status)
    assert.doesNotMatch(text(view), /reply below|Continue/, status)
    for (const option of view.container.querySelectorAll('.qcard__opt-choice')) {
      assert.equal(option.getAttribute('aria-disabled'), 'true', status)
    }
  }
})
