/* Reports whether the final open question's Submit is reachable above the composer. */
import { useLayoutEffect, useState } from 'react'

export function isFinalQuestionSubmitVisible(scrollEl, footEl, questionEl) {
  if (!scrollEl || !questionEl?.isConnected || !scrollEl.contains(questionEl)) return false
  const submit = questionEl.querySelector('.owner-requests__foot .qcard__submit, .qcard__submit')
  if (!submit?.isConnected) return false
  const row = questionEl.closest('.chat__msg')
  if (!row) return false
  // A later block in this reply, or a later transcript row, makes the open
  // question non-final. Walk only the target's ancestors, never the transcript.
  for (let node = questionEl; node && node !== row; node = node.parentElement) {
    if (node.nextElementSibling) return false
  }
  for (let node = row; node && node !== scrollEl; node = node.parentElement) {
    for (let next = node.nextElementSibling; next; next = next.nextElementSibling) {
      if (next.matches('.chat__msg') || next.querySelector('.chat__msg')) return false
    }
  }
  const viewport = scrollEl.getBoundingClientRect()
  const bottom = Math.min(viewport.bottom, footEl?.getBoundingClientRect().top ?? Infinity)
  const target = submit.getBoundingClientRect()
  return target.width > 0 && target.height > 0
    && target.top >= viewport.top && target.bottom <= bottom
}

export default function useVisibleQuestionSubmit(scrollRef, footRef, active, questionEl) {
  const [visible, setVisible] = useState(false)
  useLayoutEffect(() => {
    if (!active || !questionEl) {
      setVisible(false)
      return undefined
    }
    const scrollEl = scrollRef.current
    const footEl = footRef.current
    // Scrolling, resizing and a streaming transcript's mutations can each fire
    // many times per frame; layout is read at most once per animation frame.
    let frame = 0
    const measure = () => {
      frame = 0
      setVisible(isFinalQuestionSubmitVisible(scrollEl, footEl, questionEl))
    }
    const scheduleMeasure = () => {
      if (!frame) frame = requestAnimationFrame(measure)
    }
    measure()
    scrollEl?.addEventListener('scroll', scheduleMeasure, { passive: true })
    const resize = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(scheduleMeasure) : null
    if (scrollEl) resize?.observe(scrollEl)
    if (footEl) resize?.observe(footEl)
    resize?.observe(questionEl)
    const changes = typeof MutationObserver !== 'undefined' ? new MutationObserver(scheduleMeasure) : null
    if (scrollEl) changes?.observe(scrollEl, { childList: true, subtree: true })
    return () => {
      if (frame) cancelAnimationFrame(frame)
      scrollEl?.removeEventListener('scroll', scheduleMeasure)
      resize?.disconnect()
      changes?.disconnect()
    }
  }, [scrollRef, footRef, active, questionEl])
  return visible
}
