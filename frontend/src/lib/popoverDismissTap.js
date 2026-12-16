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
// for that click. A press that becomes a scroll never clicks: its cancel, or
// the next press, disarms the catcher.
function swallowNextClick(view) {
  const controller = new AbortController()
  const options = { capture: true, signal: controller.signal }
  view.addEventListener('click', event => {
    event.preventDefault()
    event.stopPropagation()
    controller.abort()
  }, options)
  view.addEventListener('pointercancel', () => controller.abort(), options)
  view.addEventListener('pointerdown', () => controller.abort(), options)
}

/** Guards one open panel; returns the function that stops guarding it. */
export function guardDismissTap(panel, view = panel.ownerDocument.defaultView) {
  const controller = new AbortController()
  view.addEventListener('pointerdown', event => {
    if (panel.contains(event.target) || isOwnInvoker(event.target, panel)) return
    swallowNextClick(view)
  }, { capture: true, signal: controller.signal })
  return () => controller.abort()
}
