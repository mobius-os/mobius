/** The chat composer's text field: a plain textarea until the Markdown editor's code arrives, then that editor with the same draft, caret and focus. */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { syncComposerTallState } from './composerTextareaSizing.js'

// The Markdown editor and its editor library are about a third of the chat's
// code, so they stay out of the download the shell needs before it can paint.
// One load per page: every later composer mounts the editor synchronously.
let loadedComposer = null
let composerLoad = null

export function loadMarkdownComposer() {
  composerLoad ??= import('./MarkdownComposer.jsx').then(
    module => (loadedComposer = module.default),
    error => {
      // A failed chunk fetch (offline, a deploy in between) must not stick:
      // the textarea keeps working and the next composer mount retries.
      composerLoad = null
      throw error
    },
  )
  return composerLoad
}

/**
 * What the textarea hands the editor at the swap. Selection offsets are
 * plain-text offsets in both fields, so they carry over unchanged.
 */
export function textareaHandoff(textarea) {
  if (!textarea) return null
  const start = textarea.selectionStart ?? textarea.value.length
  const end = textarea.selectionEnd ?? start
  const backward = textarea.selectionDirection === 'backward'
  return {
    selection: backward ? { anchor: end, head: start } : { anchor: start, head: end },
    focused: textarea.ownerDocument?.activeElement === textarea,
  }
}

function PlainComposer({ inputRef, textareaRef, value, onChange, onInputIntent, onKeyDown, onKeyUp,
  onPaste, onFocus, onBlur, spellCheck, onCompositionChange, ...attributes }) {
  const setRef = useCallback(element => {
    textareaRef.current = element
    inputRef.current = element
    return () => {
      if (textareaRef.current === element) textareaRef.current = null
      if (inputRef.current === element) inputRef.current = null
    }
  }, [inputRef, textareaRef])
  useLayoutEffect(() => {
    const textarea = textareaRef.current
    if (!textarea || typeof ResizeObserver === 'undefined') return undefined
    const observer = new ResizeObserver(() => syncComposerTallState(textarea, textarea.offsetHeight))
    observer.observe(textarea)
    return () => observer.disconnect()
  }, [textareaRef])
  return (
    <textarea
      ref={setRef}
      className="chat__input"
      rows={1}
      value={value}
      spellCheck={spellCheck}
      autoCapitalize="sentences"
      onChange={event => {
        onChange?.(event.target.value)
        onInputIntent?.(event.nativeEvent)
      }}
      onKeyDown={onKeyDown}
      onKeyUp={onKeyUp}
      onPaste={onPaste}
      onFocus={onFocus}
      onBlur={onBlur}
      onCompositionStart={() => onCompositionChange(true)}
      onCompositionEnd={() => onCompositionChange(false)}
      {...attributes}
    />
  )
}

/**
 * Same props as MarkdownComposer. The swap happens in one synchronous commit
 * so no keystroke can land between the two fields, and never during an IME
 * composition, whose uncommitted text lives only in the textarea.
 */
export default function ComposerEditor(props) {
  const [Editor, setEditor] = useState(() => loadedComposer)
  const textareaRef = useRef(null)
  const composingRef = useRef(false)
  const pendingSwapRef = useRef(null)
  const handoffRef = useRef(null)

  useEffect(() => {
    if (Editor) return undefined
    let live = true
    loadMarkdownComposer().then(Composer => {
      if (!live) return
      const swap = () => {
        pendingSwapRef.current = null
        if (!live) return
        handoffRef.current = textareaHandoff(textareaRef.current)
        flushSync(() => setEditor(() => Composer))
      }
      if (composingRef.current) pendingSwapRef.current = swap
      else swap()
    }, () => {})
    return () => { live = false }
  }, [Editor])

  if (!Editor) {
    return (
      <PlainComposer
        {...props}
        textareaRef={textareaRef}
        onCompositionChange={composing => {
          composingRef.current = composing
          // The committed text arrives in the input event that follows
          // compositionend in some browsers; swap after it.
          if (!composing && pendingSwapRef.current) {
            setTimeout(() => { if (!composingRef.current) pendingSwapRef.current?.() }, 0)
          }
        }}
      />
    )
  }
  const handoff = handoffRef.current
  return (
    <Editor
      {...props}
      initialSelection={handoff?.selection}
      takeFocus={handoff?.focused === true}
    />
  )
}
