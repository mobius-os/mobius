/* What a drawing over a new chat is told: where things are, in CSS pixels of
   the chat, and that something happened. Read at most once a frame, after the
   keystroke has been shown, so writing never waits for a drawing. */
import { useEffect, useRef, useState } from 'react'

const POINTER_MS = 120 // enough to look towards; a drawing never takes the pointer itself

function caretIn(box) {
  const selection = window.getSelection()
  if (!selection?.rangeCount || !box.contains(selection.focusNode)) return null
  const range = document.createRange()
  range.setStart(selection.focusNode, selection.focusOffset)
  const rect = range.getBoundingClientRect()
  return rect.height ? rect : null
}

const round = value => Math.round(value * 10) / 10

/** The chat's size, its message box, the picture above the greeting (or null)
 *  and the caret (or null). */
export function readScene(pane) {
  const box = pane.getBoundingClientRect()
  const composer = pane.querySelector('.chat__pill')?.getBoundingClientRect()
  if (!box.width || !box.height || !composer) return null
  const at = (x, y) => ({ x: round(x - box.left), y: round(y - box.top) })
  const image = pane.querySelector('.chat__empty-glyph')
  const picture = image?.getBoundingClientRect()
  const caret = caretIn(pane.querySelector('.chat__pill'))
  return {
    width: round(box.width),
    height: round(box.height),
    composer: { left: round(composer.left - box.left), right: round(composer.right - box.left), top: round(composer.top - box.top) },
    picture: picture?.width ? { ...at(picture.left + picture.width / 2, picture.top + picture.height / 2), size: image.offsetWidth, src: image.currentSrc || image.src } : null,
    caret: caret && at(caret.left, caret.top + caret.height / 2),
  }
}

/** The scene around `anchor`'s parent, or null until it can be measured. Once
 *  the first message is sent it stops following the message box: what is
 *  written there next is another message. */
export default function useNewChatScene(anchor, { text, active }) {
  const [scene, setScene] = useState(null)
  const now = useRef({ text, active, edits: 1, taps: 0, pointer: null })
  const frame = useRef(0)
  const read = useRef(() => {})

  useEffect(() => {
    const pane = anchor.current.parentElement
    const update = () => {
      frame.current = 0
      const { active: writing, text: draft, edits, taps, pointer } = now.current
      const places = readScene(pane)
      if (places) setScene({ ...places, caret: writing ? places.caret : null, edits, empty: !draft, text: draft, pointer: pointer && { ...pointer, taps }, leaving: !writing })
    }
    read.current = () => { if (!frame.current) frame.current = requestAnimationFrame(update) }
    let quiet = 0
    const onPointer = event => {
      const tap = event.type === 'pointerdown'
      if (!tap && event.timeStamp - quiet < POINTER_MS) return
      quiet = event.timeStamp
      const box = pane.getBoundingClientRect()
      if (tap) now.current.taps += 1
      now.current.pointer = { x: round(event.clientX - box.left), y: round(event.clientY - box.top) }
      read.current()
    }
    pane.addEventListener('pointermove', onPointer, { passive: true })
    pane.addEventListener('pointerdown', onPointer, { passive: true })
    const observer = new ResizeObserver(() => read.current())
    observer.observe(pane)
    const pill = pane.querySelector('.chat__pill')
    if (pill) observer.observe(pill)
    read.current()
    return () => {
      pane.removeEventListener('pointermove', onPointer)
      pane.removeEventListener('pointerdown', onPointer)
      observer.disconnect()
      cancelAnimationFrame(frame.current)
      frame.current = 0
      read.current = () => {}
    }
  }, [anchor])

  useEffect(() => {
    const { text: last, edits } = now.current
    Object.assign(now.current, { active, text: active ? text : '', edits: active && text !== last ? edits + 1 : edits })
    read.current()
  }, [text, active])
  return scene
}
