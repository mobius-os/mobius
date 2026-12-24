import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

import ListRow from '../ListRow.jsx'

const render = props => renderToStaticMarkup(createElement(ListRow, props))

test('a sidebar row keeps one anatomy: leading icon, title, trailing content, then the status column', () => {
  const html = render({
    label: 'Groceries',
    leading: createElement('i', { className: 'icon' }),
    trailing: createElement('small', null, 'Shared'),
    status: createElement('b', null, 'dot'),
  })
  assert.equal(
    html,
    '<button type="button" class="drawer__item"><i class="icon"></i>'
      + '<span class="drawer__item-text">Groceries</span><small>Shared</small>'
      + '<span class="drawer__status-slot"><b>dot</b></span></button>',
  )
})

test('a list without markers draws no status column, but a row with no marker right now keeps it aligned', () => {
  assert.doesNotMatch(render({ label: 'Notes' }), /drawer__status-slot/)
  assert.match(render({ label: 'Notes', status: null }), /<span class="drawer__status-slot"><\/span>/)
})

test('the current row is marked for sight and for assistive tech, after any surface class', () => {
  const html = render({ label: 'Notes', active: true, className: 'project-chat-row' })
  assert.match(html, /class="drawer__item project-chat-row drawer__item--active" aria-current="page"/)
  assert.doesNotMatch(render({ label: 'Notes' }), /aria-current/)
})

test('a surface keeps its own gestures and unread title through ordinary props', () => {
  const html = render({ label: 'Inbox', labelClassName: 'drawer__item-text--unread', 'data-drawer-key': 'chat:1' })
  assert.match(html, /data-drawer-key="chat:1"/)
  assert.match(html, /<span class="drawer__item-text drawer__item-text--unread">Inbox<\/span>/)
})
