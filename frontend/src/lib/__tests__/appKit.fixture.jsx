// The @mobius/ui parts that only a real page can show (appKitMounted.test.js):
// where focus goes, what a press reaches, where a floating part lands.
// `?case=` names the scene. `window.mobius.nav` is the shell's Back, faked:
// `window.back()` presses it. As in the shell, Back and `close()` both take the
// newest entry off the history, whichever target asked.
import { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  AppIcon, AppShell, Avatar, BottomNavigation, Button, CodeBlock, ConfirmDialog, ContentContainer, ContextMenu, DropdownMenu, FilePreview,
  IconButton, ListRow, Modal, Popover, ProgressBar, Section, Table, Tooltip, useToast,
} from '../../appkit/index.js'

const targets = new Map()
const entries = []
let nextId = 0
window.log = []
window.back = () => {
  const id = entries.pop()
  const onBack = targets.get(id)
  targets.delete(id)
  if (onBack) onBack()
  else window.log.push('left the app')
}
window.backTargets = () => targets.size
window.mobius = {
  nav: {
    open(label, onBack) {
      const id = nextId++
      targets.set(id, onBack)
      entries.push(id)
      return { close() { if (targets.delete(id)) entries.pop() } }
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
  discard: function Discard({ place }) {
    const [open, setOpen] = useState(false)
    const [asking, setAsking] = useState(false)
    const ask = <ConfirmDialog open={asking} title="Discard changes?" onConfirm={() => { setAsking(false); setOpen(false) }} onCancel={() => setAsking(false)} />
    return (
      <>
        <Button onClick={() => setOpen(true)}>Open</Button>
        {place === 'before' ? ask : null}
        <Modal open={open} onClose={() => setAsking(true)} title="Edit"><input aria-label="Name" />{place === 'inside' ? ask : null}</Modal>
        {place === 'after' ? ask : null}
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
  press: function Press() {
    return (
      <ContextMenu items={[{ label: 'Rename', onSelect: () => window.log.push('rename') }]}>
        <ListRow title="Row" onClick={() => window.log.push('row')} />
      </ContextMenu>
    )
  },
  toasts: function Toasts() {
    const toast = useToast()
    window.show = toast.show
    return null
  },
  content: function Content() {
    const columns = [
      { key: 'who', label: 'Supplier' }, { key: 'due', label: 'Due', numeric: true }, { key: 'net', label: 'Net', numeric: true },
      { key: 'gross', label: 'Gross', numeric: true }, { key: 'state', label: 'State' },
    ]
    const rows = [{ id: 1, who: 'Instrumentation', due: '2026-12-24', net: '€12,450.00', gross: '€14,940.00', state: 'Outstanding' }]
    const missing = 'data:image/png;base64,broken'
    return (
      <ContentContainer>
        <Table caption="First" columns={columns} rows={rows} />
        <div style={{ height: 900 }} />
        <Table caption="Second" columns={columns} rows={rows} />
        <FilePreview name="quarterly-report-final.pdf" size={2400000} actions={<><Button size="sm">Open</Button><Button size="sm">Download</Button><Button size="sm">Remove</Button></>} />
        <FilePreview name="photo.png" src={missing} />
        <FilePreview name="README" />
        <CodeBlock title="services/ingestion/pipeline/normalise_measurements_v2.py" code="x = 1" />
        <Avatar name="Ada Lovelace" src={missing} />
        <AppIcon name="Lab notes" src={missing} />
        <Section title="Progress"><ProgressBar label="Unknown" value={0 / 0} /><ProgressBar label="Half" value={50} /></Section>
      </ContentContainer>
    )
  },
}

// The app's frame fills its page, as in the shell.
document.head.insertAdjacentHTML('beforeend', '<style>html, body, #root { height: 100%; margin: 0; }</style>')

const nav = ['Today', 'Saved articles', 'Collections', 'Everything else', 'You'].map(label => ({ id: label, label, icon: <svg /> }))
const query = Object.fromEntries(new URLSearchParams(location.search))
const Case = cases[query.case]
createRoot(document.getElementById('root')).render(<AppShell bottomNav={query.nav && <BottomNavigation items={nav} value="Today" />}><Case {...query} /></AppShell>)
