/* An app's own view in a reply: who draws it, and what the reply says
   without it. The mounted behaviour is in tests/app-blocks.spec.mjs. */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import AppBlock from '../markdown/AppBlock.jsx'
import { appBlockFromToken } from '../markdown/appBlock.js'
import { withoutViews } from '../markdown/replyViews.js'
import { AppExtrasContext } from '../../AppExtras/appExtrasContext.js'
import { buildExtras } from '../../../lib/appExtras.js'
import { messageCopyText } from '../messageCopy.js'
import { appQueries } from '../../../hooks/queries.js'

const value = { app: 'example', interaction: 'view', intent: 'show:reply', title: 'Example view', data: { text: 'For the app.' } }
const parse = fields => appBlockFromToken({ type: 'code', lang: 'mobius-app', text: JSON.stringify({ ...value, ...fields }) })
const fence = (fields, ticks = '```') => `${ticks}mobius-app\n${JSON.stringify({ ...value, ...fields })}\n${ticks}`
const app = {
  id: 80, slug: 'example', name: 'Example',
  contributes: { frame_digest: 'a'.repeat(64), page_version: null, actions: [], parts: [],
    components: [{ id: 'player', title: 'Player', in: ['reply'] }] },
}

test('a view block carries its data to the app; other blocks do not ask for a view', () => {
  assert.equal(parse().view, true)
  assert.equal(parse().session, false)
  assert.deepEqual(parse().data, { text: 'For the app.' })
  for (const data of [undefined, null, 'text', 4]) assert.equal(parse({ data }).data, null)
  assert.equal(parse({ interaction: 'inline' }).view, false)
  assert.equal(parse({ inline: false }).view, false)
})

test('a view is drawn by its app’s component, and is the ordinary card without one', () => {
  const render = (apps, fields) => {
    const client = new QueryClient()
    client.setQueryData(appQueries.list.key, apps)
    return renderToStaticMarkup(createElement(QueryClientProvider, { client },
      createElement(AppExtrasContext.Provider, { value: buildExtras(apps) },
        createElement(AppBlock, { block: parse(fields) }))))
  }
  assert.match(render([app]), /class="app-extra-frame" aria-label="Example view, Example"/)
  // An app waiting for the owner's permission declares nothing yet.
  for (const html of [render([]), render([{ ...app, contributes: null }]), render([app], { component: 'other' })]) {
    assert.match(html, /md-app-block/)
    assert.doesNotMatch(html, /app-extra-frame|For the app/)
  }
})

test('Copy leaves a view, a live block and an old Listen block out; other app blocks and quoted ones stay', () => {
  assert.equal(withoutViews(`Answer.\n\n${fence()}`), 'Answer.')
  assert.equal(withoutViews(`Answer.\n\n${fence()}\n\nMore.`), 'Answer.\n\nMore.')
  assert.equal(messageCopyText({ role: 'assistant', blocks: [{ type: 'text', content: `Answer.\n\n${fence()}` }] }), 'Answer.')
  assert.equal(withoutViews('Answer.\n\n```mobius-live Orbit\n<p>Hi</p>\n```\n\nMore.'), 'Answer.\n\nMore.')
  const speech = '<section data-chat-speech hidden><script type="application/mobius-speech+json">{"version":1}</script></section>'
  assert.equal(withoutViews(`Answer.\n\n${speech}`), 'Answer.')
  assert.equal(withoutViews(`\n\nAnswer.\n\n${fence()}`), '\n\nAnswer.')
  const card = `Answer.\n\n${fence({ interaction: undefined })}`
  assert.equal(withoutViews(card), card)
  const quoted = `Write:\n\n\`\`\`\`text\n${fence()}\n\`\`\`\``
  assert.equal(withoutViews(quoted), quoted)
})
