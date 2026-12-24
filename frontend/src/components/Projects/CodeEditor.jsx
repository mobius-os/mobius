import { useEffect, useRef, useState } from 'react'
import { lineBreakOf, toEditorText, toFileText } from '../../lib/lineBreaks.js'
import { languageFor } from './codeEditorLanguages.js'
import './CodeEditor.css'

// Prose is paragraphs, so its lines always wrap. Code keeps its lines, except
// in a narrow editor (a phone), where a long line would hide where it starts.
const PROSE_EXTS = new Set(['md', 'markdown', 'txt', 'tex'])

export function wrapsLines(ext, narrow) {
  return narrow || PROSE_EXTS.has(ext)
}

/* The Projects source editor: CodeMirror with syntax colors, line numbers,
   bracket matching, search (Mod-F) and save (Mod-S), and long lines wrapped
   as wrapsLines says. CodeMirror loads on first use; until then a plain
   textarea keeps the file editable. `value`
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
  const [ready, setReady] = useState(false)
  // Latest callbacks without remounting the editor on every render.
  const callbacks = useRef({ onChange, onSave, live })
  callbacks.current = { onChange, onSave, live }
  const wrap = wrapsLines(ext, narrow)
  const initial = useRef({ value, ext, label, spellCheck, wrap, live })
  initial.current = { value, ext, label, spellCheck, wrap, live }

  useEffect(() => {
    let cancelled = false
    // The caller's handlers now, or (co-editing no longer offered) as they were.
    let joinedWith = null
    const handlers = () => callbacks.current.live || joinedWith
    Promise.all([
      import('./codeEditorSetup.js'),
      initial.current.live ? import('../../lib/liveDocument.js') : null,
    ]).then(([{ createCodeEditor }, liveModule]) => {
      if (cancelled || !hostRef.current) return
      const start = initial.current
      const lineBreak = lineBreakOf(start.value)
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
      if (liveModule && start.live) {
        const options = start.live
        joinedWith = options
        // The session's text is in the editor's form ("\n" lines); everything
        // handed back to the page is in the file's own style.
        const fileText = text => toFileText(text, editorRef.current?.lineBreak() ?? lineBreak)
        liveRef.current = liveModule.openLiveDocument({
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
          onEnd: handoff => {
            liveUpRef.current = false
            liveRef.current = null
            // Still open here, or closed with typing never confirmed.
            handlers().onEnd?.({
              ...handoff, base: fileText(handoff.base), text: fileText(handoff.text), mounted: !cancelled,
            })
          },
        })
      }
      setReady(true)
    }).catch(() => { /* keep the textarea fallback */ })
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
  }, [])

  // While the session owns the text, outside values do not replace it.
  useEffect(() => { if (!liveUpRef.current) editorRef.current?.setDoc(value) }, [value, ready])
  useEffect(() => { if (ready) void editorRef.current?.setLanguage(ext) }, [ext, ready])
  useEffect(() => { if (ready) editorRef.current?.setWrap(wrap) }, [wrap, ready])

  const saveKey = event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); onSave?.() }
  }
  return (
    <div className={`project-code-editor ${className}`.trim()}>
      <div ref={hostRef} className="project-code-editor__host" hidden={!ready} />
      {!ready && (
        // A textarea gives "\n" lines back: they return in the file's style,
        // and a file mixing styles waits for the editor rather than lose its "\r".
        <textarea className="project-code-editor__fallback" aria-label={label} value={value} spellCheck={spellCheck ? 'true' : 'false'} wrap={wrap ? 'soft' : 'off'}
          readOnly={lineBreakOf(value) === 'mixed'}
          onChange={event => onChange?.(toFileText(event.target.value, lineBreakOf(value)))} onKeyDown={saveKey} />
      )}
    </div>
  )
}
