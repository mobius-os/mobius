import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'
import { EMAIL_STYLE_LEARN_REQUEST, EMAIL_STYLE_UPDATE_REQUEST, GOOGLE_EMAIL_STYLE_KEY, GOOGLE_STATUS_KEY, emailStyleGuideText } from '../googleConnection.js'

const vite = await createSsrRenderServer()
const { default: GoogleConnection } = await vite.ssrLoadModule('/src/components/SettingsView/GoogleConnection.jsx')
after(() => vite.close())

const service = (key, connected) => ({ key, name: key, connected, notGranted: [], detail: connected ? '' : 'Not granted on the sign-in screen.', signedInAt: null })
const status = services => ({
  redirectUri: '', setupUrl: '', clientId: 'sample-client', clientKey: 'Google', vaultKey: 'Google',
  clientLocked: false, clientOpen: true, account: 'person@example.com', services,
})

function render(services, style) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  try {
    client.setQueryData(GOOGLE_STATUS_KEY, status(services))
    if (style) client.setQueryData(GOOGLE_EMAIL_STYLE_KEY, style)
    return renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(GoogleConnection, { expanded: true, active: false, onStartChat: () => {} })))
  } finally {
    client.clear()
  }
}

test('the writing style is offered only while Gmail is connected', () => {
  assert.doesNotMatch(render([service('gmail', false), service('drive', true)]), /Email writing style/)
  assert.match(render([service('gmail', true)]), /Email writing style/)
})

test('before learning, one brief line and one action', () => {
  const html = render([service('gmail', true)], { status: 'none' })
  assert.match(html, /Learn your writing style from your last sent emails into a skill\./)
  assert.match(html, />Learn my writing style</)
  assert.doesNotMatch(html, /View guide|Update from sent emails/)
})

test('learning and updating ask for the skill Settings shows, with sentences the owner really uses', () => {
  for (const request of [EMAIL_STYLE_LEARN_REQUEST, EMAIL_STYLE_UPDATE_REQUEST]) {
    assert.match(request, /email-writing-style/)
    assert.match(request, /sentences I really use/)
  }
})

test('the guide is shown to the owner without the skill file parts agents need', () => {
  const saved = '---\nname: email-writing-style\ndescription: Private.\n---\n\n<!-- mobius:marker -->\n# Email writing style\n\nKeep emails concise.\n\n## Greeting\n\n- "Good day,"\n'
  assert.equal(emailStyleGuideText(saved), 'Keep emails concise.\n\n## Greeting\n\n- "Good day,"')
  assert.equal(emailStyleGuideText(undefined), '')
})

test('a saved guide can be viewed and updated', () => {
  const ready = render([service('gmail', true)], { status: 'ready', content: '# Email writing style\nKeep emails concise.' })
  assert.match(ready, /aria-expanded="false" aria-controls="settings-google-guide"/)
  assert.match(ready, />View guide</)
  assert.match(ready, />Update from sent emails</)
  assert.doesNotMatch(ready, /Learn my writing style/)
})
