import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { lineBreakOf, toEditorText, toFileText } from '../../lib/lineBreaks.js'
import { languageFor } from './codeEditorLanguages.js'
import '../ChatView/markdown/codeColors.css'
import './CodeEditor.css'

// Prose is paragraphs, so its lines always wrap. Code keeps its lines, except
// in a narrow editor (a phone), where a long line would hide where it starts.
const PROSE_EXTS = new Set(['md', 'markdown', 'txt', 'tex'])

export function wrapsLines(ext, narrow) {
  return narrow || PROSE_EXTS.has(ext)
}

// The editor's code (CodeMirror and the co-editing client) stays out of the
// shell's first download. Opening a file to read loads it (ProjectFinder), so
// Edit normally finds it here and shows the editor at once. One load per
// page. A failed load is asked for again by the next editing session, though
// the browser may answer from the failure it remembers for that module.
let loadedEditor = null
let editorLoad = null

export function loadCodeEditor() {
  editorLoad ??= Promise.all([import('./codeEditorSetup.js'), import('../../lib/liveDocument.js')]).then(
    ([{ createCodeEditor }, { openLiveDocument }]) => (loadedEditor = { createCodeEditor, openLiveDocument }),
    error => {
      editorLoad = null
      throw error
    },
  )
  return editorLoad
}

/* The Projects source editor: CodeMirror with syntax colors, line numbers,
   bracket matching, search (Mod-F) and save (Mod-S), and long lines wrapped
   as wrapsLines says. A box someone can type in is never swapped for
   another: while the editor's code is still loading, the file shows as text
   that cannot be typed in or focused, with a note saying so; if the editor
   cannot load or start, or the person will not wait for it, a plain textarea
   edits the file for the rest of this editing session (saved the ordinary
   way, without co-editing). `value`
   stays the source of truth owned by the caller, as with a textarea, and is
   always in the file's own line-break style.

   With `live` ({ url, token, path, opened, onUp, onPending, onPeers,
   onDetach, onEnd }) the editor joins the file's co-editing session
   (lib/liveDocument.js): everyone's typing meets in one text, and the
   session, not `value`, owns the text until `onEnd`. */
export default function CodeEditor({ value, onChange, onSave, ext, label, spellCheck = false, narrow = false, className = '', live = null }) {
  const hostRef = useRef(null)
  const editorRef = useRef(null)
  const liveRef = useRef(null)
  const liveUpRef = useRef(false)
  // ready: CodeMirror; loading: the file as text to read; plain: the textarea.
  const [phase, setPhase] = useState(() => (loadedEditor ? 'ready' : 'loading'))
  const ready = phase === 'ready'
  const chosePlainRef = useRef(false)
  // Latest callbacks without remounting the editor on every render.
  const callbacks = useRef({ onChange, onSave, live })
  callbacks.current = { onChange, onSave, live }
  const wrap = wrapsLines(ext, narrow)
  const initial = useRef({ value, ext, label, spellCheck, wrap, live })
  initial.current = { value, ext, label, spellCheck, wrap, live }

  useEffect(() => {
    if (phase !== 'loading') return
    // Decided from the phase at that moment: plain text, once chosen, stays.
    const settle = next => setPhase(current => (current === 'loading' ? next : current))
    loadCodeEditor().then(() => settle('ready'), () => settle('plain'))
  }, [phase])

  // Before paint, so a loaded editor shows with no stand-in at all.
  useLayoutEffect(() => {
    if (!ready || !hostRef.current) return undefined
    let cancelled = false
    // The caller's handlers now, or (co-editing no longer offered) as they were.
    let joinedWith = null
    const handlers = () => callbacks.current.live || joinedWith
    const { createCodeEditor, openLiveDocument } = loadedEditor
    const start = initial.current
    const lineBreak = lineBreakOf(start.value)
    try {
      editorRef.current = createCodeEditor({
        parent: hostRef.current,
        lineBreak,
        doc: start.value,
        ext: start.ext,
        label: start.label,
        spellCheck: start.spellCheck,
        wrap: start.wrap,
        onChange: next => callbacks.current.onChange?.(next),
        onSave: () => callbacks.current.onSave?.(),
        onUpdate: update => liveRef.current?.changed(update),
        languageFor,
      })
    } catch {
      // The editor could not start: the plain box edits the file instead.
      hostRef.current.replaceChildren?.()
      editorRef.current = null
      setPhase('plain')
      return undefined
    }
    if (start.live) {
      const options = start.live
      joinedWith = options
      // The session's text is in the editor's form ("\n" lines); everything
      // handed back to the page is in the file's own style.
      const fileText = text => toFileText(text, editorRef.current?.lineBreak() ?? lineBreak)
      let liveEnded = false
      const endLive = handoff => {
        if (liveEnded) return
        liveEnded = true
        liveUpRef.current = false
        liveRef.current = null
        handlers().onEnd?.(handoff)
      }
      try {
        const session = openLiveDocument({
          url: options.url,
          token: options.token,
          renewToken: options.renewToken,
          path: options.path,
          opened: () => toEditorText(handlers().opened ?? start.value, lineBreak),
          host: editorRef.current.liveHost,
          onUp: text => { liveUpRef.current = true; handlers().onUp?.(fileText(text)) },
          onPending: pending => handlers().onPending?.(pending),
          onPeers: peers => {
            editorRef.current?.liveHost.showPeers(peers)
            handlers().onPeers?.(peers)
          },
          // Still open here, or closed with typing never confirmed.
          onEnd: handoff => endLive({
            ...handoff, base: fileText(handoff.base), text: fileText(handoff.text), mounted: !cancelled,
          }),
        })
        // A session can end before it is handed back (co-editing not offered).
        if (!liveEnded) liveRef.current = session
      } catch {
        // As when co-editing is not offered: this editor saves the ordinary way.
        endLive({ reason: 'unavailable', pending: false, base: start.value, text: start.value, mounted: true })
      }
    }
    return () => {
      cancelled = true
      if (liveRef.current) {
        // Closing with typing not yet confirmed: the text, what it was typed
        // on, and a way to end the session now (else it ends once confirmed).
        const { pending, confirmed, stop } = liveRef.current
        const lineBreak = editorRef.current.lineBreak()
        handlers().onDetach?.({
          pending: pending(),
          base: toFileText(confirmed(), lineBreak),
          text: toFileText(editorRef.current.liveHost.state().doc.toString(), lineBreak),
          stop,
        })
      }
      liveRef.current?.detach()
      editorRef.current?.destroy()
      editorRef.current = null
    }
    // Once ready it stays so: this runs once, and cleans up on unmount.
  }, [ready])

  // While the session owns the text, outside values do not replace it.
  useEffect(() => { if (!liveUpRef.current) editorRef.current?.setDoc(value) }, [value, ready])
  useEffect(() => { if (ready) void editorRef.current?.setLanguage(ext) }, [ext, ready])
  useEffect(() => { if (ready) editorRef.current?.setWrap(wrap) }, [wrap, ready])

  const mixedLines = !ready && lineBreakOf(value) === 'mixed'
  const saveKey = event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); onSave?.() }
  }
  return (
    <div className={`project-code-editor ${className}`.trim()}>
      <div ref={hostRef} className="project-code-editor__host" hidden={!ready} />
      {phase === 'loading' && (
        <>
          <p className="project-code-editor__loading">
            <span role="status">Opening the editor…</span>
            {/* A download can stall for good while saving still works. */}
            {!mixedLines && <button type="button" onClick={() => { chosePlainRef.current = true; setPhase('plain') }}>Edit as plain text</button>}
          </p>
          {/* Nothing typed or focused here can be lost when the editor takes its place. */}
          <pre className={`project-code-editor__reading${wrap ? ' project-code-editor__reading--wrap' : ''}`}>{value}</pre>
        </>
      )}
      {phase === 'plain' && (
        // A textarea gives "\n" lines back: they return in the file's style,
        // and a file mixing styles cannot be edited here without losing its "\r".
        <textarea className="project-code-editor__fallback" aria-label={label} value={value} spellCheck={spellCheck ? 'true' : 'false'} wrap={wrap ? 'soft' : 'off'}
          readOnly={mixedLines} autoFocus={chosePlainRef.current}
          onChange={event => onChange?.(toFileText(event.target.value, lineBreakOf(value)))} onKeyDown={saveKey} />
      )}
    </div>
  )
}
