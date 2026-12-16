import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

// The shell's sheet over an app for another chat's request, rendered with
// real React: the chat's own card, the shell's words, and the app's
// suggestion only as a tag.
const vite = await createSsrRenderServer()
const { default: OwnerRequestAnswerSheet } =
  await vite.ssrLoadModule('/src/components/AppCanvas/OwnerRequestAnswerSheet.jsx')
after(() => vite.close())

const approve = {
  id: 'req-approve', key: 'merge', kind: 'approval', revision: 3, prompt: 'Merge the release PR?',
  context: 'Checks are green.', action_key: 'github:x:merge',
  options: [{ id: '0', label: 'Merge' }, { id: '1', label: 'Not now' }],
}
const render = offer => renderToStaticMarkup(createElement(OwnerRequestAnswerSheet, {
  appName: 'Planner', themeColor: '#336699', onFinish: () => {},
  offer: { chatId: 'chat-1', chatTitle: 'Release prep', request: approve, stale: false, suggested: null, ...offer },
}))

test('the sheet shows the chat’s own card for that request, with the app’s suggestion as a tag only', () => {
  const html = render({ suggested: 'Merge' })
  // On the shell's positioned overlay over the app frame (AppCanvas.css
  // `.canvas-file-export`), never in normal flow behind it.
  assert.match(html, /^<div class="canvas-file-export canvas-owner-answer" role="dialog"/)
  assert.match(html, /<h2[^>]*>Release prep<\/h2>/)
  assert.match(html, /Opened from Planner\. Your answer goes to this chat’s agent\./)
  // The chat's card: its approval label, prompt, context and options.
  assert.match(html, /class="qcard qcard--grouped owner-requests"/)
  assert.match(html, /Approval/)
  assert.match(html, /Merge the release PR\?/)
  assert.match(html, /Checks are green\./)
  assert.match(html, /qcard__opt-tag">Suggested by Planner</)
  // Nothing is picked for the owner, and Submit waits for their pick.
  assert.doesNotMatch(html, /aria-checked="true"/)
  assert.match(html, /<button type="button" class="qcard__submit" disabled="">/)
  assert.match(html, /<button type="button">Close<\/button>/)
  assert.doesNotMatch(html, /changed since/)
})

test('a request reworded since the app read it says so', () => {
  const html = render({ stale: true })
  assert.match(html, /This changed since Planner showed it\. Read it again before you answer\./)
  assert.doesNotMatch(html, /Suggested by/)
})
