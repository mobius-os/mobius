// Möbius's confirmation as Chromium lays it out. A question longer than the
// screen (Move… into a deep new folder) starts in view and scrolls inside the
// card, with Cancel and the action still on screen, so the whole question can
// be read before it is answered. A short question keeps its compact card, and
// long details (what the action would do) scroll below a question that keeps
// its height.
import { test, before, after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from '../../../lib/__tests__/ssrRenderServer.mjs'
import { findChromium } from '../../../lib/__tests__/chromium.mjs'

const { skip, launch } = await findChromium('the confirmation layout test')
let browser, page, css, ConfirmDialog

before(async () => {
  if (skip) return
  const vite = await createSsrRenderServer()
  try {
    css = (await vite.ssrLoadModule('/src/components/ui/ConfirmDialog.css?inline')).default
    ConfirmDialog = (await vite.ssrLoadModule('/src/components/ui/ConfirmDialog.jsx')).default
  } finally {
    await vite.close()
  }
  browser = await launch()
  page = await browser.newPage()
})

after(async () => { await browser?.close() })

async function ask({ width, height, title, message, details }) {
  const dialog = renderToStaticMarkup(React.createElement(ConfirmDialog, {
    title, message, details, confirmLabel: 'Create and move', onAnswer() {},
  }))
  await page.setViewportSize({ width, height })
  // Measured at rest: without motion the card has no entrance transform.
  await page.emulateMedia({ reducedMotion: 'reduce' })
  // Möbius's universal reset (index.css) sizes every box by its border.
  await page.setContent(`<!doctype html><html><head>
    <style>:root { --font: Arial, sans-serif; --text: #222; --muted: #666; --surface: #fff; --border: #ccc; }
    *, *::before, *::after { box-sizing: border-box; } body { margin: 0; }</style><style>${css}</style></head><body>${dialog}</body></html>`)
  return page.evaluate(() => {
    const box = selector => document.querySelector(selector).getBoundingClientRect()
    const body = document.querySelector('.confirm-dialog__body')
    const buttons = [...document.querySelectorAll('.confirm-dialog__button')].map(button => {
      const { top, bottom } = button.getBoundingClientRect()
      return { top, bottom }
    })
    const scrolls = body.scrollHeight > body.clientHeight + 1
    body.scrollTop = body.scrollHeight
    const end = box('.confirm-dialog__message').bottom - body.getBoundingClientRect().bottom
    const details = document.querySelector('.confirm-dialog__details')
    return {
      card: box('.confirm-dialog').toJSON(), title: box('.confirm-dialog__title').top, buttons, scrolls, end,
      bodyClipped: body.scrollHeight > body.clientHeight + 1,
      detailsScroll: details ? details.scrollHeight > details.clientHeight + 1 : null,
    }
  })
}

const deepFolder = Array.from({ length: 70 }, (_, level) => `folder-${String(level).padStart(2, '0')}-name`).join('/')

test('a question longer than a phone screen starts in view and scrolls above the answers', { skip }, async () => {
  const width = 360
  const height = 640
  const shown = await ask({
    width, height,
    title: 'Create a new folder?',
    message: `There is no folder “${deepFolder}” in this project now. Moving “notes.md” there creates it.`,
  })
  assert.ok(shown.card.top >= 0 && shown.card.bottom <= height, `the card fits the screen: ${JSON.stringify(shown.card)}`)
  assert.ok(shown.title >= 0, `the question starts in view: ${shown.title}`)
  for (const button of shown.buttons) assert.ok(button.top >= 0 && button.bottom <= height, `an answer is on screen: ${JSON.stringify(button)}`)
  assert.equal(shown.scrolls, true, 'the question scrolls inside the card')
  assert.ok(shown.end <= 1, `the end of the question can be scrolled into view: ${shown.end}`)
})

test('a short question keeps a compact card that does not scroll', { skip }, async () => {
  const shown = await ask({ width: 1280, height: 800, title: 'Delete “notes.md”?', message: 'This cannot be undone.' })
  assert.equal(shown.scrolls, false)
  assert.ok(shown.card.height < 220, `the card is only as tall as its question: ${shown.card.height}`)
})

test('long details scroll below the question, which keeps its height', { skip }, async () => {
  const width = 360
  const height = 640
  const lines = Array.from({ length: 120 }, (_, line) => React.createElement('div', { key: line }, `+ changed line ${line}`))
  const shown = await ask({
    width, height,
    title: 'Build this app source?',
    message: 'These are the changes it would build.',
    details: React.createElement('pre', null, lines),
  })
  assert.ok(shown.card.top >= 0 && shown.card.bottom <= height, `the card fits the screen: ${JSON.stringify(shown.card)}`)
  assert.ok(shown.title >= 0, `the question starts in view: ${shown.title}`)
  assert.equal(shown.bodyClipped, false, 'the question is shown whole')
  assert.equal(shown.detailsScroll, true, 'the details scroll')
  for (const button of shown.buttons) assert.ok(button.top >= 0 && button.bottom <= height, `an answer is on screen: ${JSON.stringify(button)}`)
})
