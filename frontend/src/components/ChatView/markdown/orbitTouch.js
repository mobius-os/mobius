/* Own two-finger camera gestures without intercepting single-finger scroll. */

function measure(touches) {
  if (touches.length !== 2) return null
  const [a, b] = Array.from(touches)
  return {
    y: (a.clientY + b.clientY) / 2,
    span: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY),
  }
}

export function bindOrbitTouch(canvas, changeView) {
  let pair = null
  function move(event) {
    const next = measure(event.targetTouches)
    if (!pair || !next) return
    // Both positions come from the same event, so parallel motion does not
    // briefly zoom while the browser is delivering individual pointer moves.
    event.preventDefault()
    changeView({
      // Swiping down tilts the near surface down, revealing the top.
      pitch: (next.y - pair.y) * .009,
      zoom: pair.span > 0 ? next.span / pair.span : 1,
    })
    pair = next
  }

  function sync(event) {
    const next = measure(event.targetTouches)
    if (next && !pair) canvas.addEventListener('touchmove', move, { passive: false })
    if (!next && pair) canvas.removeEventListener('touchmove', move)
    pair = next
  }

  function begin(event) {
    sync(event)
    // Reserve the pair at contact, before a later move starts native scrolling.
    if (pair) event.preventDefault()
  }

  canvas.addEventListener('touchstart', begin, { passive: false })
  const transitions = ['touchend', 'touchcancel']
  for (const type of transitions) canvas.addEventListener(type, sync, { passive: true })
  return () => {
    canvas.removeEventListener('touchstart', begin)
    for (const type of transitions) canvas.removeEventListener(type, sync)
    canvas.removeEventListener('touchmove', move)
  }
}
