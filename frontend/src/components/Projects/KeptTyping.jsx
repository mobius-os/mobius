import { useEffect, useState } from 'react'
import { writeClipboardText } from '../../runtime/clipboard.js'
import Button from '../ui/Button.jsx'
import { forgetLeftTyping, leftTyping, onLeftTyping } from '../../lib/typingCopies.js'

// Typing this recent may still be on its way from another open tab.
const SETTLE_MS = 3000

/* Typing an earlier visit could not save (lib/typingCopies.js), to copy, keep
   as a new file, or discard. It is never put back into its file, which may
   have changed since. One whose file holds exactly its text (it was saved
   just as the page went) is forgotten without asking. `onKeep(copy)` saves
   one as a new file; without it (a viewer) that is not offered. */
export default function KeptTyping({ source, busy, onKeep }) {
  const scope = source.typingScope ?? source.id
  const [left, setLeft] = useState([])
  const [copied, setCopied] = useState(null)
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    let timer = null
    const look = async () => {
      clearTimeout(timer)
      const found = leftTyping(scope)
      const settled = found.filter(copy => Date.now() - copy.at >= SETTLE_MS)
      if (settled.length < found.length) timer = setTimeout(look, SETTLE_MS)
      const kept = await Promise.all(settled.map(async copy => {
        try {
          const response = await source.readFile(copy.path)
          if (!response.ok || (await response.json()).content !== copy.text) return copy.key
        } catch { return copy.key }
        if (active) forgetLeftTyping(copy)
        return null
      }))
      // Only what is still there now that the files are read.
      if (active) setLeft(leftTyping(scope).filter(copy => kept.includes(copy.key)))
    }
    const stop = onLeftTyping(look)
    void look()
    return () => { active = false; clearTimeout(timer); stop() }
  }, [source, scope])
  const attempt = async work => {
    setError('')
    try { await work() } catch (cause) { setError(cause?.message || 'That did not work. The text is still here.') }
  }
  const copyText = async copy => {
    const done = await writeClipboardText(copy.text)
    setCopied(done ? copy.key : null)
    if (!done) throw new Error('Couldn’t copy. Open Show text and copy it from there.')
  }
  return left.map(copy => (
    <div key={copy.key} className="project-finder__conflict project-finder__kept" role="status">
      <div>
        <strong>Unsaved text from {copy.path}</strong>
        <span>Typed {new Date(copy.at).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })} and not saved to the file.</span>
        <details><summary>Show text</summary><pre>{copy.text}</pre></details>
        {error && <span role="alert">{error}</span>}
      </div>
      <div>
        <Button size="sm" onClick={() => attempt(() => copyText(copy))}>{copied === copy.key ? 'Copied' : 'Copy'}</Button>
        {onKeep && <Button size="sm" variant="outline" disabled={busy} onClick={() => attempt(() => onKeep(copy))}>Keep as a new file</Button>}
        <Button size="sm" variant="outline" disabled={busy} onClick={() => forgetLeftTyping(copy)}>Discard</Button>
      </div>
    </div>
  ))
}
