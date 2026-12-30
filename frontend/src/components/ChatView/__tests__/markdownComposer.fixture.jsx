/** Browser fixture for the real composer without an account, network, or agent execution. */
import React, { useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ChatInputBar from '../ChatInputBar.jsx'
import BrainUsageIcon from '../BrainUsageIcon.jsx'
import { editorText, editorSelection, selectEditorRange } from '../textEditor.js'
import { reconcileComposerTextarea } from '../composerTextareaSizing.js'
import '../ChatView.css'
import { DESKTOP_DENSITY_CLASS } from '../../../lib/desktopDensity.js'
const params = new URLSearchParams(location.search)
// `?shell`: the shell's desktop density, base box sizing and full-width footer
// form, in a roomy pane.
const inShell = params.has('shell')
if (inShell) {
  document.documentElement.classList.add(DESKTOP_DENSITY_CLASS)
  document.head.append(Object.assign(document.createElement('style'), {
    textContent: '*, *::before, *::after { box-sizing: border-box; } .chat__form { width: 100%; }',
  }))
}
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
function Fixture() {
  const [input, setInput] = useState('')
  const [files, setFiles] = useState([])
  const [listening, setListening] = useState(false)
  const [queued, setQueued] = useState(params.has('queued') ? [{ cid: 'queued', content: 'queued message', _kind: 'queued' }] : [])
  const listeningRef = useRef(false)
  listeningRef.current = listening
  const inputRef = useRef(null)
  const slashTriggerRef = useRef(null)
  const submits = useRef([])
  const intents = useRef([])
  const send = event => { event?.preventDefault?.(); submits.current.push(input); setInput('') }
  window.composerFixture = {
    text: () => editorText(inputRef.current),
    selection: () => editorSelection(inputRef.current),
    select: (from, to) => selectEditorRange(inputRef.current, from, to),
    replace: setInput,
    attachments: setFiles,
    reconcile: () => reconcileComposerTextarea(inputRef.current),
    // The Brain menu's Slash commands entry.
    slashCommands: () => slashTriggerRef.current?.(),
    submissions: submits.current,
    intents: intents.current,
  }
  return <div className="chat" style={{ '--composer-room': '600px', width: `min(${inShell ? 900 : 600}px, 100%)` }}>
    <ChatInputBar sending={params.has('sending')} questionBlocked={params.has('question')} onStop={() => {}} chatId="fixture" input={input} inputRef={inputRef} onInputChange={setInput}
      onInputIntent={event => intents.current.push(event.type)}
      onSubmit={send} onSubmitSteer={send} listening={listening} listeningRef={listeningRef} queuedMessages={queued}
      onSaveQueued={async (cid, content) => { setQueued(rows => rows.map(row => ({ ...row, content }))); return 'saved' }} onToggleVoice={() => setListening(value => !value)}
      messageHistory={[{ key: 'old', kind: 'sent', text: 'older **message**' }]}
      leftButtons={<div className="composer-plus"><button type="button" className="chat__plus chat__brain-usage" aria-label="Composer settings"><BrainUsageIcon leftPercent={50} rightPercent={25} /></button></div>}
      slashTriggerRef={slashTriggerRef} provider="claude"
      pendingFiles={files} onRemoveFile={id => setFiles(current => current.filter(file => file.id !== id))} />
  </div>
}
createRoot(document.getElementById('root')).render(
  <QueryClientProvider client={client}><Fixture /></QueryClientProvider>,
)
