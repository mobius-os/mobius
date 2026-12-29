import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import Notice, { NOTICE_TONES } from '../Notice.jsx'

const render = (props, body = 'Credit balance is too low.') =>
  renderToStaticMarkup(createElement(Notice, props, body))

test('the four status tones share one card and name their tone', () => {
  assert.deepEqual(NOTICE_TONES, ['error', 'warning', 'success', 'info'])
  for (const tone of NOTICE_TONES) {
    const html = render({ tone, title: 'Title' })
    assert.match(html, new RegExp(`^<div class="m-notice" data-tone="${tone}">`))
    assert.match(html, /<span class="m-notice__icon" aria-hidden="true"><svg/)
    assert.match(html, /<span class="m-notice__title">Title<\/span>/)
  }
})

test('an unknown tone reads as information, never as an error', () => {
  assert.match(render({ tone: 'loud', title: 'Queued' }), /data-tone="info"/)
})

test('a titled notice announces title and message together; the aside stays on the title row', () => {
  const html = render({
    tone: 'error',
    title: 'Error',
    role: 'alert',
    aside: createElement('button', { type: 'button' }, 'Copy'),
  })
  assert.match(html,
    /<div class="m-notice__body" role="alert"><div class="m-notice__head"><span class="m-notice__title">Error<\/span><button type="button">Copy<\/button><\/div>Credit balance is too low\.<\/div>/)
})

test('a caller with its own body and icon keeps its markup and classes', () => {
  const html = render({
    tone: 'warning',
    className: 'chat__text--error chat__text--parked',
    icon: createElement('span', { className: 'chat__lifecycle-icon' }),
  }, createElement('div', { className: 'chat__error-status' }, 'Provider limit reached'))
  assert.equal(html,
    '<div class="m-notice chat__text--error chat__text--parked" data-tone="warning"><span class="chat__lifecycle-icon"></span><div class="chat__error-status">Provider limit reached</div></div>')
})

test('only the icon wears the tone; the card and its text are drawn like every other card', () => {
  const css = readFileSync(new URL('../Notice.css', import.meta.url), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '')
  const toned = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(([, , body]) => body.includes('var(--notice-tone)'))
    .map(([, selector]) => selector.trim())
  assert.deepEqual(toned, ['.m-notice.m-notice.m-notice > .chat__lifecycle-icon', '.m-notice__icon'])
})
