/* A tap elsewhere in the chat closes what the foot's rows opened over it. The
   tap still does what it does there, and scrolling or selecting text closes
   nothing. */
import { FOOT_OPENED } from './footHeight.js'

// What holds the foot's rows.
const CARDS = '.chat__foot-handoffs, .queued'
const PREVIEW = '.integrated-chat-layer--rise'
const TAP_MOVE = 10
const TAP_MS = 500

const closers = new Map()
const closingTogether = new WeakSet()
let press = null

// By place, not by target: a card lets presses between its rows through.
function pressedAway(event, chat) {
  const { target, clientX: x, clientY: y } = event
  // While a helper's conversation is up, a tap closes that (IntegratedChatPanel).
  if (!chat?.contains(target) || target.closest('[role="dialog"]') || chat.querySelector(PREVIEW)) return false
  return ![...chat.querySelectorAll(CARDS)].some(card => {
    const box = card.getBoundingClientRect()
    return x >= box.left && x <= box.right && y >= box.top && y <= box.bottom
  })
}

function onPointer(event) {
  const start = press
  press = null
  if (event.type === 'pointerdown') {
    if (event.isPrimary && event.button === 0) press = event
    return
  }
  if (event.type !== 'pointerup' || start?.pointerId !== event.pointerId || event.timeStamp - start.timeStamp > TAP_MS
    || Math.hypot(event.clientX - start.clientX, event.clientY - start.clientY) > TAP_MOVE) return
  // What is open inside another opened region goes down with it.
  const regions = [...closers.keys()].filter(region => !region.parentElement.closest(FOOT_OPENED)
    && pressedAway(start, region.closest('.chat')))
  for (const region of regions) {
    if (regions.length > 1) closingTogether.add(region)
    closers.get(region)()
  }
}

const TYPES = ['pointerdown', 'pointerup', 'pointercancel']

/** Close `region`, which a row opened, on a tap elsewhere in its chat. */
export function closeOnTapAway(region, close) {
  if (!closers.size) for (const type of TYPES) document.addEventListener(type, onPointer, true)
  closers.set(region, close)
  return () => {
    closers.delete(region)
    if (!closers.size) for (const type of TYPES) document.removeEventListener(type, onPointer, true)
  }
}

/** Whether `region` closes in one tap with others, so that none can sink alone. */
export const closesWithOthers = region => closingTogether.delete(region)
