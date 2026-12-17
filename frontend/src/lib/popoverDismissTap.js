/**
 * A tap outside an open popover="auto" panel closes it (the browser's light
 * dismiss), and the browser then delivers that same tap's click to whatever
 * lies underneath, so one tap both closed the panel and pressed a button
 * behind it. guardDismissTap makes such a tap only close the panel.
 */

// The panel's own toggle button is not light-dismissed: its click toggles the
// panel closed, so it must still arrive.
function isOwnInvoker(target, panel) {
  return target?.closest?.('[popovertarget]')?.popoverTargetElement === panel
}

// The dismissing press arrives before its click, so it arms a one-shot catcher
// for the click of that same gesture: from the same pointer, and never a
// keyboard activation (detail 0). A gesture that ends without its click (a
// scroll's pointercancel, another button's auxclick) or any later press or key
// disarms it, so it cannot catch a click that belongs to something else.
function swallowClickOf(press, view) {
  const controller = new AbortController()
  const options = { capture: true, signal: controller.signal }
  const disarm = () => controller.abort()
  view.addEventListener('click', event => {
    disarm()
    if (event.detail === 0 || (event.pointerId ?? press.pointerId) !== press.pointerId) return
    event.preventDefault()
    event.stopPropagation()
  }, options)
  for (const type of ['auxclick', 'pointercancel', 'pointerdown', 'keydown']) {
    view.addEventListener(type, disarm, options)
  }
}

/** Guards one open panel; returns the function that stops guarding it. */
export function guardDismissTap(panel, view = panel.ownerDocument.defaultView) {
  const controller = new AbortController()
  view.addEventListener('pointerdown', event => {
    // Only the primary pointer's main button ends in a click.
    if (!event.isPrimary || event.button !== 0) return
    if (panel.contains(event.target) || isOwnInvoker(event.target, panel)) return
    swallowClickOf(event, view)
  }, { capture: true, signal: controller.signal })
  return () => controller.abort()
}
