/**
 * Settings → Customization "Auto" sidebar: while it peeks over the content,
 * close it when the pointer leaves it, on a press outside it, on Escape, or
 * when focus moves into an app frame.
 *
 * Leaving is read at the sidebar's own boundary (`pointerout` and where the
 * pointer went), not only from the next move in the shell document: an app
 * frame swallows every later move, press and key, so the shell would never see
 * them and the peek would stay over the app (Review Bot, PR #2683). The frame
 * itself stays interactive the whole time.
 *
 * Returns the cleanup.
 */
export const SIDEBAR_PEEK_PARTS = '.drawer, .shell__bar, .shell__sidebar-handle'

export function watchSidebarPeek(close, { doc = document, win = window, delay = 250 } = {}) {
  let timer = 0
  const inside = (target) => Boolean(target?.closest?.(SIDEBAR_PEEK_PARTS))
  const closeSoon = () => {
    win.clearTimeout(timer)
    timer = win.setTimeout(close, delay)
  }
  const onMove = (event) => {
    if (inside(event.target)) win.clearTimeout(timer)
    else closeSoon()
  }
  // relatedTarget is null when the pointer enters a frame or leaves the window.
  const onOut = (event) => { if (inside(event.target) && !inside(event.relatedTarget)) closeSoon() }
  const onOver = (event) => { if (inside(event.target)) win.clearTimeout(timer) }
  const onDown = (event) => { if (!inside(event.target)) close() }
  const onKey = (event) => { if (event.key === 'Escape') close() }
  const onBlur = () => close()
  doc.addEventListener('pointermove', onMove)
  doc.addEventListener('pointerout', onOut)
  doc.addEventListener('pointerover', onOver)
  doc.addEventListener('pointerdown', onDown, true)
  doc.addEventListener('keydown', onKey)
  win.addEventListener('blur', onBlur)
  return () => {
    win.clearTimeout(timer)
    doc.removeEventListener('pointermove', onMove)
    doc.removeEventListener('pointerout', onOut)
    doc.removeEventListener('pointerover', onOver)
    doc.removeEventListener('pointerdown', onDown, true)
    doc.removeEventListener('keydown', onKey)
    win.removeEventListener('blur', onBlur)
  }
}
