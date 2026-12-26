// The @mobius/ui parts that only a real page can show (appKitMounted.test.js):
// where focus goes, what a press reaches, where a floating part lands.
// `?case=` names the scene. `window.mobius.nav` is the shell's Back, faked:
// `window.back()` presses it.
import { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { AppShell, Button, ConfirmDialog, DropdownMenu, IconButton, Modal, Popover, Tooltip } from '../../appkit/index.js'

const targets = []
window.log = []
window.back = () => targets.pop()?.onBack()
window.backTargets = () => targets.length
window.mobius = {
  nav: {
    open(label, onBack) {
      const target = { onBack }
      targets.push(target)
      return { close() { const i = targets.indexOf(target); if (i >= 0) targets.splice(i, 1) } }
    },
  },
}

const cases = {
  back: function Back({ dismissible }) {
    const [open, setOpen] = useState(false)
    return (
      <>
        <Button onClick={() => setOpen(true)}>Open</Button>
        <ConfirmDialog open={open} title="Delete?" onConfirm={() => {}} onCancel={dismissible === 'no' ? undefined : () => setOpen(false)} />
      </>
    )
  },
  save: function Save() {
    const [open, setOpen] = useState(false)
    const field = useRef(null)
    const saved = useRef(false)
    useEffect(() => { if (!open && saved.current) field.current.focus() }, [open])
    return (
      <>
        <Button onClick={() => setOpen(true)}>Open</Button>
        <input ref={field} aria-label="Next" />
        <Modal open={open} onClose={() => setOpen(false)} title="Add"><Button onClick={() => { saved.current = true; setOpen(false) }}>Save</Button></Modal>
      </>
    )
  },
  menu: function Menu() {
    const [open, setOpen] = useState(false)
    const anchor = useRef(null)
    return (
      <>
        <Tooltip content="Open the panel"><button ref={anchor} type="button" onClick={() => setOpen(true)}>Open</button></Tooltip>
        <Popover open={open} anchorRef={anchor} label="Panel" onClose={(why) => { window.log.push(why); setOpen(false) }}>
          <DropdownMenu label="More" trigger={<Button>More</Button>} items={[{ label: 'Rename', onSelect: () => window.log.push('rename') }]} />
        </Popover>
      </>
    )
  },
  edges: function Edges() {
    const [rows, setRows] = useState(1)
    const [open, setOpen] = useState(false)
    const anchor = useRef(null)
    window.grow = () => setRows(8)
    const at = (style) => ({ position: 'fixed', ...style })
    return (
      <>
        <div style={at({ top: 8, right: 8 })}><Tooltip delay={0} content="Add"><IconButton label="Add" icon={<svg />} /></Tooltip></div>
        <div style={at({ bottom: 8, left: 200 })}><Tooltip delay={0} content="Send"><IconButton label="Send" icon={<svg />} /></Tooltip></div>
        <button ref={anchor} type="button" style={at({ bottom: 60, left: 20 })} onClick={() => setOpen(true)}>Open</button>
        <Popover open={open} anchorRef={anchor} label="Panel" onClose={() => setOpen(false)}>{Array.from({ length: rows }, (_, i) => <p key={i} style={{ height: 36 }}>Row</p>)}</Popover>
      </>
    )
  },
}

const query = Object.fromEntries(new URLSearchParams(location.search))
const Case = cases[query.case]
createRoot(document.getElementById('root')).render(<AppShell><Case {...query} /></AppShell>)
