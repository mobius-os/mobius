// A provider-limit card with its auto-continue switch, for autoContinueSwitchMounted.test.js.
// `window.show()` mounts it, so a test can hold or fail its switch's download
// first.
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import ErrorCard from '../../components/ChatView/ErrorCard.jsx'
import '../../index.css'
import '../../components/ChatView/ChatView.css'

function Card() {
  const [enabled, setEnabled] = useState(true)
  return <ErrorCard autoResume={enabled}
    block={{ type: 'error', resumable: true, message: 'The five hour limit is reached. '.repeat(6), pause: { kind: 'usage_limit', check_at: '2035-03-06T08:45:00Z' } }}
    autoResumeControl={{ enabled, onToggle: () => setEnabled(!enabled) }}>
    <div className="chat__recovery-actionbar"><button type="button" className="chat__recovery-action">Try now</button></div>
  </ErrorCard>
}

const root = createRoot(document.getElementById('root'))
root.render(<p>A paused chat</p>)
window.show = () => root.render(<Card />)
