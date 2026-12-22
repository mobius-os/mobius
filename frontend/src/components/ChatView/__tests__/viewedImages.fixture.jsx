// Two image strips in a scrolling transcript, one far below the fold, over
// the real ActivityStretch. The test serves the pictures. Content is invented.
import { createRoot } from 'react-dom/client'
import ActivityStretch from '../ActivityStretch.jsx'
import '../ChatView.css'

const views = (prefix, count) => Array.from({ length: count }, (_, idx) => ({
  idx,
  item: {
    type: 'tool', tool: 'Read', status: 'done', tool_use_id: `${prefix}-${idx}`,
    input: `/data/chats/pictures/media/${prefix}-${idx}.png`,
  },
}))

createRoot(document.getElementById('root')).render(
  <div className="chat__scroll" style={{ height: '100vh', overflowY: 'auto' }}>
    <ActivityStretch entries={views('top', 14)} chatId="pictures" surfaceKey="a" />
    <div style={{ height: 3000 }} />
    <ActivityStretch entries={views('far', 2)} chatId="pictures" surfaceKey="b" />
  </div>,
)
