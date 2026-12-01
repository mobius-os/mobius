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
 * draft does. */

import { useCallback, useEffect, useRef, useState } from 'react'

// After the page is back, how long a chooser that reported neither a file nor
// a cancel still counts as open (it holds the block where it is).
export const CHOOSER_SETTLE_MS = 1500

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

/**
 * `onUnplaced(files)` takes files whose entry is gone or cannot take them.
 * Returns the hidden `input` to render outside the transcript, `pick(target)`
 * to open the chooser for `{ requestId, revision }` (synchronously, inside
 * the tap), `attachRef` for the block to install its attach on, and
 * `picking`: a chooser opened from the block is still open, so the owner is
 * still in the block.
 */
export default function useOwnerAnswerFiles({ onUnplaced }) {
  const inputRef = useRef(null)
  const targetRef = useRef(null)
  const attachRef = useRef(null)
  const onUnplacedRef = useRef(onUnplaced)
  onUnplacedRef.current = onUnplaced
  const [picking, setPicking] = useState(false)

  const pick = useCallback(target => {
    targetRef.current = target
    setPicking(true)
    // Within the tap: a phone opens the chooser only with its activation.
    inputRef.current?.click()
  }, [])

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
    setPicking(false)
    deliverAnswerFiles(target, files, attachRef.current, list => onUnplacedRef.current?.(list))
  }
  // A dismissed chooser sends `cancel` to the input, natively: React does
  // not deliver it for an input.
  useEffect(() => {
    const node = inputRef.current
    if (!node) return undefined
    const onCancel = () => {
      targetRef.current = null
      setPicking(false)
    }
    node.addEventListener('cancel', onCancel)
    return () => node.removeEventListener('cancel', onCancel)
  }, [])

  const input = (
    <input ref={inputRef} type="file" multiple className="qcard__file-input" style={{ display: 'none' }} aria-label="Attach files to your answer"
      onChange={onChange} />
  )
  return { input, pick, attachRef, picking }
}
