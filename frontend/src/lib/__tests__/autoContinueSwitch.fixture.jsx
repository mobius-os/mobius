// A paused chat's next-retry row, for autoContinueSwitchMounted.test.js.
// `window.show()` mounts it, so a test can hold or fail its switch's download
// first.
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { RetryNextRow } from '../../components/ChatView/ErrorCard.jsx'
import '../../index.css'
import '../../components/ChatView/ChatView.css'

function Row() {
  const [enabled, setEnabled] = useState(true)
  return <RetryNextRow retryAt="2035-03-06T08:45:00Z"
    autoResumeControl={{ enabled, onToggle: () => setEnabled(!enabled) }} />
}

const root = createRoot(document.getElementById('root'))
root.render(<p>A paused chat</p>)
window.show = () => root.render(<Row />)
