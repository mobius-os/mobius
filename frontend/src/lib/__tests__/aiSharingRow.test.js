/* Settings offers the phone app's AI data sharing screen only where the app has one. */
import { after, test } from 'node:test'
import assert from 'node:assert/strict'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: AiSharingRow } = await vite.ssrLoadModule('/src/components/SettingsView/AiSharingRow.jsx')
after(() => vite.close())

const render = native => renderToStaticMarkup(createElement(AiSharingRow, { native }))

test('a browser, the Android app and an older iPhone app show no AI data sharing row', () => {
  assert.equal(render(undefined), '')
  assert.equal(render({ signOut() {} }), '')
})

test('the row opens the AI data sharing screen of an app that has one', () => {
  let opened = 0
  const native = { openAiSharing() { opened += 1 } }
  assert.match(render(native), /AI data sharing/)
  AiSharingRow({ native }).props.onClick()
  assert.equal(opened, 1)
})
