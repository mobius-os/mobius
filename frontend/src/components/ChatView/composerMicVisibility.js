/** Observe the painted draft, not its character count or caret position. The
 *  mic is an overlay: this never measures by editing the document or changes
 *  the space reserved for the editor. */
export function watchComposerMic(group) {
  const row = group.closest('.chat__input-line')
  if (!row) return
  const mic = group.querySelector('.chat__mic')
  const icon = mic?.querySelector('svg')
  if (!icon) return

  let frame = 0
  const measure = () => {
    frame = 0
    // Alone in its slot, the mic never lies over the draft.
    const beside = !group.querySelector('.chat__action--rest')
    const content = row.querySelector('.chat__markdown-input .cm-content')
    const scroller = content?.closest('.cm-scroller')
    // The plain textarea shown until the editor loads has no text boxes to
    // measure, so there any draft hides the mic.
    let covered = Boolean(beside && row.querySelector('textarea.chat__input')?.value)
    // The placeholder is painted inside a line, but it is not a draft.
    if (scroller && beside && !content.querySelector('.cm-placeholder')) {
      // Compute the mic's landing slot, not its in-flight position. A pasted
      // draft can already cover the slot before the slide animation finishes.
      const bounds = group.getBoundingClientRect()
      const glyph = icon.getBoundingClientRect()
      const style = getComputedStyle(group)
      const gap = parseFloat(style.getPropertyValue('--mic-slide-gap')) || 0
      const center = bounds.left + bounds.width / 2
        + (style.direction === 'rtl' ? 1 : -1) * (bounds.width + gap)
      // Leave about three letters early, so the mic is gone before the text
      // reaches it even while typing quickly.
      const reach = glyph.width / 2 + 24
      const left = center - reach
      const right = center + reach
      const clip = scroller.getBoundingClientRect()
      const top = Math.max(clip.top, glyph.top)
      const bottom = Math.min(clip.bottom, glyph.bottom)
      const inBand = rect => top < bottom && rect.bottom > top && rect.top < bottom

      const range = row.ownerDocument.createRange()
      covered = Array.from(content.querySelectorAll('.cm-line')).some(line => {
        if (!line.textContent || !inBand(line.getBoundingClientRect())) return false
        range.selectNodeContents(line)
        return Array.from(range.getClientRects()).some(rect => (
          rect.width > 0 && inBand(rect) && rect.right > left && rect.left < right
        ))
      })
    }
    group.toggleAttribute('data-mic-covered', covered)
  }
  const schedule = () => { if (!frame) frame = requestAnimationFrame(measure) }

  // Text changes include paste, IME, Markdown decorations and the editor's
  // initial mount. Scroll matters for capped drafts; resize for responsive wrap.
  const text = new MutationObserver(schedule)
  text.observe(row, { childList: true, characterData: true, subtree: true })
  // The primary button changes state in place, by class.
  text.observe(group, { attributes: true, attributeFilter: ['class'], subtree: true })
  const size = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(schedule)
  size?.observe(row)
  row.addEventListener('scroll', schedule, { capture: true, passive: true })
  // Typing in the textarea changes its value, not the DOM.
  row.addEventListener('input', schedule)
  row.ownerDocument.fonts?.addEventListener('loadingdone', schedule)
  schedule()
  return () => {
    cancelAnimationFrame(frame)
    text.disconnect()
    size?.disconnect()
    row.removeEventListener('scroll', schedule, true)
    row.removeEventListener('input', schedule)
    row.ownerDocument.fonts?.removeEventListener('loadingdone', schedule)
    group.removeAttribute('data-mic-covered')
  }
}
