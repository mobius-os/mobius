/* A link to send, with its Copy button: project People and a chat's sharing
   sheet. Styles: ProjectCollaborationPanel.css (`share-link`). */
import { useState } from 'react'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import Copy from 'lucide-react/dist/esm/icons/copy.mjs'
import Button from '../ui/Button.jsx'
import './ProjectCollaborationPanel.css'

export default function LinkToCopy({ url, label }) {
  const [copied, setCopied] = useState(false)
  const [error, setError] = useState('')
  async function copy() {
    setError('')
    try { await navigator.clipboard.writeText(url); setCopied(true) }
    catch { setError('Copy failed. Select the link and copy it manually.') }
  }
  return <>
    <div className="share-link">
      <input className="m-input" readOnly value={url} aria-label={label} onFocus={event => event.currentTarget.select()} />
      <Button variant="outline" size="lg" onClick={copy}>{copied ? <><Check size={14} /> Copied</> : <><Copy size={14} /> Copy</>}</Button>
    </div>
    {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}
  </>
}
