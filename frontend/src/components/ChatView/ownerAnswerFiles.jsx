/* The question block's file chooser, owned by the chat view rather than the
 * block.
 *
 * On a phone the system chooser puts the page in the background: it is hidden
 * and shown again, focus and the keyboard go, and the chat reads itself again
 * on return. Meanwhile the block may step aside, move, or be drawn again from
 * scratch, so an input inside it can be gone when the file comes back, and its
 * change event then reaches nothing. This input lives as long as the chat
 * view, the entry it was opened for is held here by request id and revision,
 * and a file always lands: on that entry wherever the block now is, or, when
 * the entry can no longer take it, in the message box, as a closed entry's
 * draft does.
 *
 * The paperclip is a <label> for this input, so a click on it opens the
 * chooser by the browser's own activation rather than a scripted `.click()`
 * on a hidden input, which a browser, a policy or an extension may refuse
 * without a word. The input is visually hidden but still rendered (never
 * `display: none`), so it stays activatable.
 *
 * A chooser the browser closes by itself, at once, is told on the entry it was
 * opened for. Chrome does this when a file dialog it opened earlier for the
 * same window is still pending out of sight (on another Space, or behind a
 * fullscreen window): it cancels each new one within milliseconds, with no
 * blur, until the browser is quit. A person cannot dismiss a dialog that fast,
 * so a cancel within CLOSED_AT_ONCE_MS of the press, the window never having
 * lost focus or been hidden, is that case. */

import { useCallback, useEffect, useId, useRef, useState } from 'react'

// After the page is back, how long a chooser that reported neither a file nor
// a cancel still counts as open (it holds the block where it is).
export const CHOOSER_SETTLE_MS = 1500
// A cancel sooner than this after the press, with no blur, was the browser's.
export const CLOSED_AT_ONCE_MS = 300

/**
 * Where a chosen file goes: `attach(target, files)` is the block's own
 * attach, true when the entry took them; otherwise `unplaced(files)` (the
 * message box). Never drops a file.
 */
export function deliverAnswerFiles(target, files, attach, unplaced) {
  if (!files.length) return 'none'
  if (target && attach?.(target, files)) return 'entry'
  unplaced?.(files)
  return 'composer'
}

// Out of sight but rendered, so a label still activates it; at the pane's
// top left, inside its box, so focus on it never scrolls anything.
const VISUALLY_HIDDEN = {
  position: 'absolute', top: 0, left: 0, width: 1, height: 1, margin: 0, padding: 0, border: 0,
  overflow: 'hidden', clipPath: 'inset(50%)', whiteSpace: 'nowrap', opacity: 0,
}

/**
 * `onUnplaced(files)` takes files whose entry is gone or cannot take them.
 * Returns the hidden `input` to render outside the transcript;
 * `attachControl(target, { disabled })`, the props that make an entry's
 * paperclip a label for it, for `{ requestId, revision }`; `pick(target)`, the
 * scripted way to open it (synchronously, inside the tap); `attachRef` for
 * the block to install its attach on; `picking`: a chooser opened from
 * the block is still open, so the owner is still in the block; and
 * `closedAtOnce`, the `{ requestId, revision }` whose chooser the browser
 * closed by itself, until a file is next chosen (or null).
 */
export default function useOwnerAnswerFiles({ onUnplaced }) {
  const inputId = `owner-answer-files-${useId()}`
  const inputRef = useRef(null)
  const targetRef = useRef(null)
  const attachRef = useRef(null)
  const onUnplacedRef = useRef(onUnplaced)
  onUnplacedRef.current = onUnplaced
  // The paperclip whose label activation is under way: focus the label hands
  // the input goes back to it, so the owner is still in the block.
  const activatingRef = useRef(null)
  const [picking, setPicking] = useState(false)
  // When the latest chooser was asked for, and whether the window has since
  // lost focus or been hidden (an open dialog normally takes focus).
  const openingRef = useRef(null)
  const [closedAtOnce, setClosedAtOnce] = useState(null)
  const begin = useCallback(target => {
    targetRef.current = target
    openingRef.current = { target, at: Date.now(), left: false }
    setPicking(true)
  }, [])
  useEffect(() => {
    if (typeof window === 'undefined' || typeof document === 'undefined') return undefined
    const left = () => { if (openingRef.current) openingRef.current.left = true }
    const hidden = () => { if (document.visibilityState === 'hidden') left() }
    window.addEventListener('blur', left)
    document.addEventListener('visibilitychange', hidden)
    return () => {
      window.removeEventListener('blur', left)
      document.removeEventListener('visibilitychange', hidden)
    }
  }, [])

  const pick = useCallback(target => {
    begin(target)
    // Within the tap: a phone opens the chooser only with its activation.
    inputRef.current?.click()
  }, [begin])

  const attachControl = (target, { disabled = false } = {}) => {
    // Inert: no label target, not focusable, as a disabled button.
    if (disabled) return { 'aria-disabled': 'true' }
    return {
      htmlFor: inputId,
      role: 'button',
      tabIndex: 0,
      onPointerDown: () => { targetRef.current = target },
      onKeyDown: event => {
        if (event.key !== 'Enter' && event.key !== ' ') return
        // Space would scroll the transcript; neither key activates a label.
        event.preventDefault()
        if (event.repeat) return
        pick(target)
      },
      onClick: event => {
        begin(target)
        // The label's own default now focuses the input and opens the chooser.
        activatingRef.current = event.currentTarget
        setTimeout(() => { activatingRef.current = null }, 0)
      },
    }
  }

  // A chooser closed without a change or a cancel (some phones send
  // neither) stops holding the block shortly after the page is back. The
  // target stays, so a late file still finds its entry.
  useEffect(() => {
    if (!picking || typeof window === 'undefined') return undefined
    let timer = null
    const settle = () => {
      if (document.visibilityState === 'hidden') return
      clearTimeout(timer)
      timer = setTimeout(() => setPicking(false), CHOOSER_SETTLE_MS)
    }
    window.addEventListener('focus', settle)
    document.addEventListener('visibilitychange', settle)
    return () => {
      clearTimeout(timer)
      window.removeEventListener('focus', settle)
      document.removeEventListener('visibilitychange', settle)
    }
  }, [picking])

  const onChange = event => {
    const files = Array.from(event.target.files || [])
    event.target.value = ''
    const target = targetRef.current
    targetRef.current = null
    openingRef.current = null
    setPicking(false)
    if (files.length) setClosedAtOnce(null)
    deliverAnswerFiles(target, files, attachRef.current, list => onUnplacedRef.current?.(list))
  }
  const onFocus = () => {
    const control = activatingRef.current
    if (control?.isConnected) control.focus?.({ preventScroll: true })
  }
  // A dismissed chooser sends `cancel` to the input, natively: React does
  // not deliver it for an input, so the input's ref listens for it.
  const bindInput = useCallback(node => {
    inputRef.current = node
    if (!node) return undefined
    const onCancel = () => {
      const opening = openingRef.current
      openingRef.current = null
      targetRef.current = null
      setPicking(false)
      if (opening && !opening.left && Date.now() - opening.at < CLOSED_AT_ONCE_MS) setClosedAtOnce(opening.target)
    }
    node.addEventListener('cancel', onCancel)
    return () => {
      node.removeEventListener('cancel', onCancel)
      if (inputRef.current === node) inputRef.current = null
    }
  }, [])

  const input = (
    <input ref={bindInput} id={inputId} type="file" multiple data-owner-answer-files="" data-attach="owner-answer" tabIndex={-1} aria-hidden="true"
      aria-label="Attach files to your answer" style={VISUALLY_HIDDEN} onChange={onChange} onFocus={onFocus} />
  )
  return { input, inputId, attachControl, pick, attachRef, picking, closedAtOnce }
}
