import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import ChatPanels from '../ChatPanels.jsx'

// Panels load on first open, so each open one renders its "Opening…" line here.
function panelsShown(names, props) {
  const open = Object.fromEntries(names.map(name => [name, true]))
  const html = renderToStaticMarkup(createElement(ChatPanels, {
    panels: { open, hide: () => {} },
    chatId: 'chat-1',
    chatInfo: {},
    embedded: false,
    canReadUsage: true,
    started: true,
    onCompact: () => {},
    diffEntries: [],
    changesReturnFocusRef: { current: null },
    ...props,
  }))
  return html.split('Opening…').length - 1
}

const EVERY_PANEL = ['inspector', 'context', 'summary', 'changes', 'network', 'usage']

test('a chat draws exactly the panels that are open', () => {
  assert.equal(panelsShown([]), 0)
  for (const name of EVERY_PANEL) assert.equal(panelsShown([name]), 1, name)
  assert.equal(panelsShown(EVERY_PANEL), EVERY_PANEL.length)
})

// The inspector, summary, changes and network read the owner's system prompt
// and other chats, so an embed never draws them, even when asked to.
test('an embedded chat draws only context, and usage when its session holds it', () => {
  const embedded = { embedded: true, canReadUsage: false }
  for (const name of EVERY_PANEL) {
    assert.equal(panelsShown([name], embedded), name === 'context' ? 1 : 0, name)
  }
  assert.equal(panelsShown(['usage'], { embedded: true, canReadUsage: true }), 1)
})
