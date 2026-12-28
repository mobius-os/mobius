/* What a row above the composer opens, always rendered before (above) that row.
   The foot is anchored to the bottom, so opening upward leaves the row, and
   everything under it, exactly where it was tapped: the same tap closes it.
   The content rises from behind its row and sinks back into it. It draws over
   the chat, which does not move (restingFootHeight); `reserved` content is part
   of the foot at rest, so the chat keeps room for it. */
import { useLayoutEffect, useRef, useState } from 'react'
import { FOOT_FLOATING, FOOT_SCROLLER, fitFoot, listHeightWithout, makesRoomFor } from './footHeight.js'
import { useHelperPanel } from './helperPanelContext.js'
import { closeOnTapAway, closesWithOthers } from './footTapAway.js'

// Every surface that grows with what opens inside it.
const CARD = '.chat__progress-rail, .chat__wait-card, .chat__handoffs, .queued'
const RISE_MS = 280
const SINK_MS = 200
const TIMING = { easing: 'cubic-bezier(0.32, 0.72, 0, 1)', fill: 'both' }

/** What moves when `region` appears: its content and everything above it in
 *  the foot travel its height, and the card itself is uncovered from the old
 *  top edge. A list that is full passes on only what it grew by. */
export function riseSteps(region) {
  const foot = region.closest('.chat__foot')
  if (!foot) return []
  let distance = region.offsetHeight
  const steps = [{ node: region.firstElementChild, distance }]
  for (let node = region; node && node !== foot; node = node.parentElement) {
    if (node.matches(FOOT_SCROLLER)) {
      distance = Math.max(0, node.offsetHeight - listHeightWithout(node, [region]))
    }
    if (node.matches(CARD)) {
      steps.push({ node, distance, radius: getComputedStyle(node).borderTopLeftRadius })
    }
    for (let above = node.previousElementSibling; above; above = above.previousElementSibling) {
      steps.push({ node: above, distance })
    }
  }
  return steps.filter(step => step.node && step.distance > 0)
}

function play(region, open, onEnd) {
  const timing = { ...TIMING, duration: open ? RISE_MS : SINK_MS, direction: open ? 'normal' : 'reverse' }
  const steps = riseSteps(region)
  const animations = [
    ...steps.map(({ node, distance, radius }) => node.animate(
      radius === undefined
        ? { translate: [`0 ${distance}px`, '0 0'] }
        : { clipPath: [`inset(${distance}px 0 0 round ${radius})`, `inset(0 round ${radius})`] },
      timing,
    )),
    // What gives up room for it shrinks at the same pace, so rows above that
    // travel only as far as the foot really grows.
    ...(steps.length ? makesRoomFor(region) : []).map(({ node, property, from, to }) => node.animate(
      { [property]: [`${from}px`, `${to}px`] }, timing,
    )),
  ]
  if (animations[0]) animations[0].onfinish = onEnd
  return animations
}

const still = region => !region?.animate || !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

/** `onTapAway` closes it when the reader taps elsewhere in the chat. */
export default function FootRise({ open, reserved = false, onTapAway, className = '', children }) {
  // Kept mounted while it sinks away.
  const [shown, setShown] = useState(open)
  if (open && !shown) setShown(true)
  const regionRef = useRef(null)
  const wasOpen = useRef(open)
  const running = useRef([])
  const held = useRef(null)
  const panel = useHelperPanel()
  const tapAway = useRef(onTapAway)
  useLayoutEffect(() => { tapAway.current = onTapAway })
  useLayoutEffect(() => {
    const region = regionRef.current
    const foot = region?.closest?.('.chat__foot')
    if (!foot) return undefined
    fitFoot(foot)
    if (reserved) return () => fitFoot(foot, [region])
    // The room also changes with the pane, the composer and the other rows.
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(() => fitFoot(foot))
    for (const node of [region, foot, foot.offsetParent, foot.querySelector(FOOT_FLOATING), ...[...foot.querySelectorAll(FOOT_SCROLLER)].map(list => list.firstElementChild)]) {
      if (node) observer?.observe(node)
    }
    return () => {
      observer?.disconnect()
      fitFoot(foot, [region])
    }
  }, [shown, reserved])
  const stop = () => {
    for (const animation of running.current) animation.cancel()
    running.current = []
  }
  useLayoutEffect(() => {
    if (wasOpen.current === open) return
    wasOpen.current = open
    const region = regionRef.current
    // A helper's conversation stands on the rows, where this would open under it.
    if (open && !reserved) panel?.collapse()
    const settle = () => {
      if (open) return stop()
      const line = region?.nextElementSibling
      if (line && region.closest(FOOT_SCROLLER)) held.current = { line, top: line.getBoundingClientRect().top }
      setShown(false)
    }
    if (region && closesWithOthers(region)) return settle()
    // Tapped again on its way: turn back from where it is.
    if (running.current.length) {
      running.current[0].onfinish = settle
      for (const animation of running.current) animation.reverse()
      return
    }
    running.current = still(region) ? [] : play(region, open, settle)
    if (!running.current.length) settle()
  }, [open])
  useLayoutEffect(() => (open && !reserved && regionRef.current
    ? closeOnTapAway(regionRef.current, () => tapAway.current?.()) : undefined), [open, reserved])
  // The closed end state holds until the content is gone, so nothing flashes.
  useLayoutEffect(() => {
    if (shown) return
    stop()
    // In a scrolled list the line may have been pinned, or the list may now be
    // shorter: scroll it back to where it was tapped, as far as the list can.
    const { line, top } = held.current || {}
    held.current = null
    const list = line?.closest(FOOT_SCROLLER)
    if (list) list.scrollTop += line.getBoundingClientRect().top - top
  }, [shown])
  useLayoutEffect(() => stop, [])
  if (!shown) return null
  return <div ref={regionRef} data-reserved={reserved || undefined}
    className={`chat__foot-rise${className ? ` ${className}` : ''}`}>
    <div>{children}</div>
  </div>
}
