/* The parts every people-and-link sharing screen draws the same way: a person's
   initials and a private link with its Copy button (project People, a chat's
   sharing sheet). Styles: ProjectCollaborationPanel.css (`share-*`). */
import { useState } from 'react'
import Check from 'lucide-react/dist/esm/icons/check.mjs'
import Copy from 'lucide-react/dist/esm/icons/copy.mjs'
import Button from '../ui/Button.jsx'
import './ProjectCollaborationPanel.css'

export function initials(name) {
  return String(name || '?').trim().replace(/^@/, '').split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase() || '?'
}

// A private link to send, shown once: only its digest is kept.
export function LinkToCopy({ url, label }) {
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
