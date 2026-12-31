/** Browser fixture for chat tables and quotes: the real markdown renderer and chat
 * stylesheets in an assistant reply, without an account, network, or agent.
 * `window.tableFixture.show(markdown)` replaces the reply's text. */
import React, { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { StandardMarkdown } from '../markdown/BlockRenderer.jsx'
import '../../../index.css'
import '../ChatView.css'

const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })

function Fixture() {
  const [text, setText] = useState('')
  window.tableFixture = { show: setText }
  return <div className="chat">
    <ul className="chat__list">
      <li className="chat__text chat__text--assistant"><StandardMarkdown text={text} allowAppBlocks /></li>
    </ul>
  </div>
}

createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}><Fixture /></QueryClientProvider>,
)
