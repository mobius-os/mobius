// The shell's confirm sheet for an app's publish request, alone over an empty
// pane, with the fake changes read (publishFixtureData.js) behind
// `window.publishRead`. `?files=<n>` sets how many files change. A read that
// finds the record changed shows the sheet again, as AppCanvas does, with the
// changed notice and a fresh digest. All content is invented.
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import OwnerConfirmSheet from '../../AppCanvas/OwnerConfirmSheet.jsx'
import '../../AppCanvas/AppCanvas.css'
import { publication, publishChanges, publishEarlier, publishFacts, publishList, servePublishChanges } from './publishFixtureData.js'

const params = new URLSearchParams(location.search)
const list = publishList(Number(params.get('files') || 40))
const publishRead = window.publishRead = { reads: [], changed: false }
const nativeFetch = window.fetch.bind(window)
window.fetch = async (input, options = {}) => {
  const path = new URL(String(input?.url || input), location.href).pathname
  return path === '/api/owner-grants/publish-changes' ? servePublishChanges(options, list, publishRead) : nativeFetch(input, options)
}
localStorage.setItem('token', 'fixture-token')
window.confirmed = 0

const preview = digest => ({ headline: 'Open a draft pull request on acme/notes', facts: publishFacts, verb: 'Send', tone: 'caution',
  changes: { ...publishChanges(list), earlier_list: publishEarlier }, approval_sha256: publication.approval_sha256, digest })

function Pane() {
  const [request, setRequest] = useState({ phase: 'ready', appId: 7, scope: { record_id: publication.record_id }, preview: preview('d1') })
  return (
    <div style={{ position: 'relative', height: '100vh', background: 'var(--bg)' }}>
      <OwnerConfirmSheet appName="Contribute" request={request} onCancel={() => {}}
        onConfirm={() => { window.confirmed += 1 }}
        onChanged={() => {
          publishRead.changed = false
          setRequest(shown => ({ ...shown, notice: 'This changed after you looked.', preview: preview('d2') }))
        }} />
    </div>
  )
}

createRoot(document.getElementById('root')).render(<Pane />)
