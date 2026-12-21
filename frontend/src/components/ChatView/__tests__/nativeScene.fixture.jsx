/** Browser fixture: an assistant reply with a native scene between paragraphs. */
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { StandardMarkdown } from '../markdown/BlockRenderer.jsx'

const fences = {
  ball: '```mobius-3d\n{"scene":"ball"}\n```',
  'christmas-tree': '```mobius-3d\n{"scene":"christmas-tree"}\n```',
}
const params = new URLSearchParams(location.search)
const fence = fences[params.get('scene')]
// A tall lead-in places the scene far below the transcript's first screen.
const spacer = params.has('far') ? <div style={{ height: '5000px' }} /> : null

// StrictMode, as main.jsx renders the app, so effect re-runs are exercised too.
createRoot(document.getElementById('root')).render(<StrictMode>
  <QueryClientProvider client={new QueryClient()}>
    <div className="chat__scroll" style={{ height: '600px', overflowY: 'auto' }}>
      {spacer}
      <StandardMarkdown allowAppBlocks text={`Before the scene.\n\n${fence}\n\nAfter the scene.`} />
    </div>
    <button type="button">Send</button>
  </QueryClientProvider>
</StrictMode>)
