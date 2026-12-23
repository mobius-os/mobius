/* A member invited by link works in an isolated tab on the owner's Möbius. */
import test, { after } from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createSsrRenderServer } from './ssrRenderServer.mjs'

// Stand in for the project screen, to read what the link tab asks of it.
const memberProjectStub = {
  name: 'member-project-stub',
  enforce: 'pre',
  load(id) {
    if (!id.endsWith('/components/Projects/MemberProject.jsx')) return null
    return `import React from 'react'
      export default function MemberProject(props) {
        return React.createElement('i', {
          'data-open-in-new-tab': String(props.allowOpenInNewTab),
          'data-back': String(typeof props.onBack),
          'data-leave': String(typeof props.onLeave),
        })
      }`
  },
}

const vite = await createSsrRenderServer({ plugins: [memberProjectStub] })
const { default: SharedProjectWorkspace } = await vite.ssrLoadModule('/src/components/Projects/SharedProjectWorkspace.jsx')
after(() => vite.close())

test('a link member\'s Result offers no Open in new tab into the owner\'s shell', () => {
  const markup = renderToStaticMarkup(React.createElement(SharedProjectWorkspace, {
    projectId: 'project-7', projectSeed: { name: 'Garden' },
  }))
  assert.match(markup, /data-open-in-new-tab="false"/)
})

test('a link member\'s project has no Back that ends their access: leaving is offered by name instead', () => {
  const markup = renderToStaticMarkup(React.createElement(SharedProjectWorkspace, {
    projectId: 'project-7', projectSeed: { name: 'Garden' }, exit: { label: 'Leave', onClick: () => {} },
  }))
  assert.match(markup, /data-back="undefined"/)
  assert.match(markup, /data-leave="function"/)
})
