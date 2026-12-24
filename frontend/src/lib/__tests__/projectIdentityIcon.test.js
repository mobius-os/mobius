import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

const vite = await createSsrRenderServer()
const { default: ProjectIdentityIcon } = await vite.ssrLoadModule('/src/components/Projects/ProjectIdentityIcon.jsx')
after(() => vite.close())

const LINKED = { template: { kind: 'mini-app', imported_from: { kind: 'app', id: '7', management: 'linked' } } }
const APP = { id: 7, name: 'Kitchen timer', icon_url: '/api/apps/7/icon?v=1' }

function render(project, { apps, size = 44 } = {}) {
  const client = new QueryClient()
  if (apps) client.setQueryData(['apps'], apps)
  return renderToStaticMarkup(React.createElement(QueryClientProvider, { client },
    React.createElement(ProjectIdentityIcon, { project, size })))
}

test('each kind of project has its own drawing, and an unfamiliar kind keeps the folder', () => {
  const drawing = kind => render({ template: { kind } }).match(/lucide-([\w-]+)/)[1]
  const kinds = ['blank', 'mini-app', 'game', 'latex', 'web', 'slides', 'sheet', 'visualization', 'document', 'github']
  assert.equal(new Set(kinds.map(drawing)).size, kinds.length)
  assert.equal(drawing('from-a-new-app'), drawing('blank'))
})

test('a project linked to an installed app wears that app’s own icon', () => {
  const markup = render(LINKED, { apps: [APP] })
  assert.match(markup, /project-identity-icon--app/)
  assert.match(markup, /src="\/api\/apps\/7\/icon\?v=1&amp;size=128"/)
})

test('a linked project keeps its drawing while its app is unknown or has no icon', () => {
  for (const apps of [undefined, [], [{ ...APP, icon_url: null }]]) {
    const markup = render(LINKED, { apps })
    assert.match(markup, /project-identity-icon--disc/)
    assert.match(markup, /lucide-blocks/)
  }
})

test('a picked color tints the disc, and a tiny icon is the drawing alone', () => {
  assert.match(render({ color: '#8b5cf6' }), /data-tinted="true"[^>]*--project-icon-accent:#8b5cf6/)
  assert.doesNotMatch(render({}), /data-tinted/)
  assert.match(render({}, { size: 16 }), /project-identity-icon--bare/)
})
