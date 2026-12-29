import { useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import useDialogFocus from '../useDialogFocus.js'

const query = new URLSearchParams(window.location.search)
const rows = Number(query.get('rows'))
const top = Number(query.get('top'))
const bare = query.has('bare')
// `?drawer`: a drawer stands open over the page, as on a phone, and hides it
// from screen readers. `window.closeDrawer()` is Back.
const withDrawer = query.has('drawer')
window.used = []

function Dialog({ onClose }) {
  const ref = useRef(null)
  useDialogFocus({ containerRef: ref, onClose })
  return <div style={{ position: 'fixed', inset: `${top}px 0 0`, background: '#0008' }}>
    <div ref={ref} role="dialog" aria-modal="true" aria-label="Question" style={{ position: 'absolute', bottom: 0 }}>
      {bare ? 'Working…' : <>
        <button type="button" onClick={onClose}>Close</button>
        <input aria-label="Answer" />
      </>}
    </div>
  </div>
}

function Page() {
  const [open, setOpen] = useState(false)
  const [drawer, setDrawer] = useState(withDrawer)
  window.closeDrawer = () => flushSync(() => setDrawer(false))
  window.openDialog = () => setOpen(true)
  const use = event => window.used.push(event.target.textContent)
  return <div>
    <header style={{ height: 60 }} onClick={use}><button type="button">Menu</button></header>
    {withDrawer && <nav aria-hidden={!drawer} style={{ position: 'fixed', inset: '0 80px 0 0' }}><button type="button">A chat</button></nav>}
    <main aria-hidden={drawer || undefined} onClick={use}>
      <button type="button" onClick={() => setOpen(true)}>Open</button>
      <input aria-label="Message" onKeyDown={event => event.key === 'Enter' && setOpen(true)} />
      <div className="app"><iframe title="App" srcDoc="<button>In the app</button>" /></div>
      {Array.from({ length: rows }, (_, i) => <p key={i}>Message {i} <button type="button">Copy {i}</button></p>)}
    </main>
    {open && <Dialog onClose={() => setOpen(false)} />}
    <button type="button" onClick={use} style={{ position: 'fixed', zIndex: 1, left: 100, top: 200 }}>Over everything</button>
    <div onClick={use} style={{ position: 'fixed', inset: 0, zIndex: 1, pointerEvents: 'none' }}>
      <button type="button" style={{ position: 'absolute', left: 100, top: 260, pointerEvents: 'auto' }}>In a see-through layer</button>
    </div>
  </div>
}

createRoot(document.getElementById('root')).render(<Page />)
