import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import Button from '../Button.jsx'

const render = (props, label = 'Save') => renderToStaticMarkup(createElement(Button, props, label))

test('a button is the filled, medium, non-submitting button unless told otherwise', () => {
  assert.equal(render({}), '<button type="button" class="m-btn" data-variant="filled" data-size="md">Save</button>')
})

test('variant, tone, size and block are data attributes on the one shared class', () => {
  assert.equal(
    render({ variant: 'outline', color: 'danger', size: 'lg', block: true }),
    '<button type="button" class="m-btn" data-variant="outline" data-color="danger" data-size="lg" data-block="">Save</button>',
  )
})

test("a caller's class places the button and never replaces its look", () => {
  assert.match(render({ className: 'confirm-dialog__button', variant: 'outline' }), /class="m-btn confirm-dialog__button" data-variant="outline"/)
})

test('a form can still ask for a submit button, and disabled reaches the element', () => {
  assert.match(render({ type: 'submit', disabled: true }), /^<button type="submit" class="m-btn"[^>]* disabled="">/)
})

test('a button with an href is a link with the same look', () => {
  assert.equal(
    render({ href: 'https://example.com', target: '_blank', rel: 'noopener noreferrer', size: 'sm', variant: 'outline' }, 'Open'),
    '<a href="https://example.com" class="m-btn" data-variant="outline" data-size="sm" target="_blank" rel="noopener noreferrer">Open</a>',
  )
})

test('as a span it is only the look, with no button semantics of its own', () => {
  assert.equal(
    render({ as: 'span', variant: 'outline', size: 'sm' }, 'Connect'),
    '<span class="m-btn" data-variant="outline" data-size="sm">Connect</span>',
  )
})
