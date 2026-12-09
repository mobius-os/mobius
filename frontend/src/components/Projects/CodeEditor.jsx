import { useEffect, useRef, useState } from 'react'
import { lineBreakOf, toFileText } from '../../lib/lineBreaks.js'
import './CodeEditor.css'

/* The Projects source editor: CodeMirror with syntax colors, line numbers,
   bracket matching, search (Mod-F) and save (Mod-S). CodeMirror loads on
   first use; until then a plain textarea keeps the file editable. `value`
   stays the source of truth owned by the caller, as with a textarea, and is
   always in the file's own line-break style. */
export default function CodeEditor({ value, onChange, onSave, ext, label, spellCheck = false, className = '' }) {
  const hostRef = useRef(null)
  const editorRef = useRef(null)
  const [ready, setReady] = useState(false)
  // Latest callbacks without remounting the editor on every render.
  const callbacks = useRef({ onChange, onSave })
  callbacks.current = { onChange, onSave }
  const initial = useRef({ value, ext, label, spellCheck })
  initial.current = { value, ext, label, spellCheck }

  useEffect(() => {
    let cancelled = false
    import('./codeEditorSetup.js').then(({ createCodeEditor }) => {
      if (cancelled || !hostRef.current) return
      const start = initial.current
      editorRef.current = createCodeEditor({
        parent: hostRef.current,
        lineBreak: lineBreakOf(start.value),
        doc: start.value,
        ext: start.ext,
        label: start.label,
        spellCheck: start.spellCheck,
        onChange: next => callbacks.current.onChange?.(next),
        onSave: () => callbacks.current.onSave?.(),
      })
      setReady(true)
    }).catch(() => { /* keep the textarea fallback */ })
    return () => {
      cancelled = true
      editorRef.current?.destroy()
      editorRef.current = null
    }
  }, [])

  useEffect(() => { editorRef.current?.setDoc(value) }, [value, ready])
  useEffect(() => { if (ready) void editorRef.current?.setLanguage(ext) }, [ext, ready])

  const saveKey = event => {
    if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 's') { event.preventDefault(); onSave?.() }
  }
  return (
    <div className={`project-code-editor ${className}`.trim()}>
      <div ref={hostRef} className="project-code-editor__host" hidden={!ready} />
      {!ready && (
        // A textarea gives "\n" lines back: they return in the file's style,
        // and a file mixing styles waits for the editor rather than lose its "\r".
        <textarea className="project-code-editor__fallback" aria-label={label} value={value} spellCheck={spellCheck ? 'true' : 'false'}
          readOnly={lineBreakOf(value) === 'mixed'}
          onChange={event => onChange?.(toFileText(event.target.value, lineBreakOf(value)))} onKeyDown={saveKey} />
      )}
    </div>
  )
}
