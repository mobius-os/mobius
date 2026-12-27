/* The app component opened from a button, by where it was opened: under one
   reply, or over one chat's message box. One at a time in each
   place; pressing its button again closes it, and so does leaving the chat. */
import { useEffect, useSyncExternalStore } from 'react'

const opened = new Map()
const listeners = new Set()
const notify = () => listeners.forEach(listener => listener())
const subscribe = listener => {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

export const replySlot = (chatId, replyKey) => `reply:${chatId}:${replyKey}`
export const composerSlot = chatId => `composer:${chatId}`

export function openExtra(slot, extra, item) {
  const current = opened.get(slot)
  if (current?.extra.key === extra.key) opened.delete(slot)
  else opened.set(slot, { extra, item, id: crypto.randomUUID() })
  notify()
}

export function closeExtra(slot) {
  if (opened.delete(slot)) notify()
}

/** What is open in `slot`. `hidden` is whether this copy of the chat is off
 *  screen: coming back must not start a component over, or its sound. */
export function useOpenedExtra(slot, hidden) {
  useEffect(() => (hidden ? undefined : () => closeExtra(slot)), [slot, hidden])
  return useSyncExternalStore(subscribe, () => opened.get(slot) || null, () => null)
}
