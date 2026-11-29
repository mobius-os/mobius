import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement as h, Fragment } from 'react'
import { renderToStaticMarkup as render } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { ChatHttpError } from '../sendErrors.js'

const vite = await createSsrRenderServer()
after(() => vite.close())
const { sendFailureNotice } = await vite.ssrLoadModule('/src/components/ChatView/HelperChatSendNotice.jsx')

test('a refused send in a helper chat links back to the parent chat', () => {
  const error = new ChatHttpError(409, { code: 'delegation_managed', parentChatId: 'parent chat/1' })
  const html = render(h(Fragment, null, sendFailureNotice(error)))
  assert.match(html, /^This is a helper’s chat\. Message it from its <a /)
  assert.match(html, /href="\/shell\?chat=parent%20chat%2F1"/)
  assert.match(html, />parent chat<\/a>\.$/)
})

test('without a parent id, or for other failures, the notice stays plain copy', () => {
  assert.equal(
    sendFailureNotice(new ChatHttpError(409, { code: 'delegation_managed' })),
    'This is a helper’s chat. Message it from its parent chat.',
  )
  assert.equal(typeof sendFailureNotice(new ChatHttpError(500)), 'string')
})

test('an owner send the helper cannot take now shows why, with the parent chat linked', () => {
  const error = new ChatHttpError(409, {
    code: 'delegation_managed',
    reason: 'helper_stopped',
    detail: 'This helper was stopped. Ask its parent chat to start a new one.',
    parentChatId: 'parent-1',
  })
  const html = render(h(Fragment, null, sendFailureNotice(error)))
  assert.match(html, /^This helper was stopped\. Ask its <a /)
  assert.match(html, /href="\/shell\?chat=parent-1"/)
  assert.match(html, />parent chat<\/a> to start a new one\.$/)
  assert.doesNotMatch(html, /Message it from its/)
})

test('a specific refusal that does not name the parent chat still links it', () => {
  const error = new ChatHttpError(409, {
    code: 'delegation_managed',
    reason: 'helper_cannot_resume',
    detail: 'This helper can’t continue.',
    parentChatId: 'parent-2',
  })
  const html = render(h(Fragment, null, sendFailureNotice(error)))
  assert.match(html, /^This helper can’t continue\. Open its <a [^>]*>parent chat<\/a>\.$/)
  // Without a parent link it stays plain copy, the server's own words.
  assert.equal(
    sendFailureNotice(new ChatHttpError(409, {
      code: 'delegation_managed', reason: 'helper_cannot_resume', detail: 'This helper can’t continue.',
    })),
    'This helper can’t continue. Open its parent chat.',
  )
})
