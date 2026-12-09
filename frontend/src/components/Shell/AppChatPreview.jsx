/* A chat an app asked to preview (`moebius:open-chat` with `preview: true`),
   read in the integrated chat panel inside that app's own pane: docked beside
   the app in a wide pane, or a sheet over a narrow one. One preview per app;
   it closes on Close, Open chat, or when the app leaves the screen, so a
   hidden app never keeps reading a chat. */
import { lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'

// The chat renderer loads only when an app actually previews a chat.
const BackgroundChatPreview = lazy(() => import('../ChatView/BackgroundChatPreview.jsx'))

// `previews` maps an app id (as a string) to the chat id it is previewing. An
// app that left the screen before its request settled (an open-existing-chat
// check is async) gets no preview, so none pops up when it returns.
export function showAppChatPreview(previews, appId, chatId, visibleAppIds) {
  const key = String(appId)
  if (!visibleAppIds.has(key) || previews[key] === chatId) return previews
  return { ...previews, [key]: chatId }
}

export function closeAppChatPreview(previews, appId) {
  const key = String(appId)
  if (!(key in previews)) return previews
  const { [key]: _closed, ...rest } = previews
  return rest
}

export function keepVisibleAppChatPreviews(previews, visibleAppIds) {
  const hidden = Object.keys(previews).filter(key => !visibleAppIds.has(key))
  return hidden.reduce(closeAppChatPreview, previews)
}

/** The workspace's app previews, and the pane element each one opens in. */
export function useAppChatPreviews(visibleAppIds) {
  const [previews, setPreviews] = useState({})
  const hosts = useRef(new Map())
  const visibleAppIdsRef = useRef(visibleAppIds)
  useEffect(() => {
    visibleAppIdsRef.current = visibleAppIds
    setPreviews(current => keepVisibleAppChatPreviews(current, visibleAppIds))
  }, [visibleAppIds])
  const show = useCallback((appId, chatId) => {
    setPreviews(current => showAppChatPreview(current, appId, chatId, visibleAppIdsRef.current))
  }, [])
  const close = useCallback(appId => {
    setPreviews(current => closeAppChatPreview(current, appId))
  }, [])
  // One stable ref per app pane: `attach` is the pane's callback ref.
  const hostRef = useCallback(appId => {
    const key = String(appId)
    let ref = hosts.current.get(key)
    if (!ref) {
      ref = { current: null }
      ref.attach = node => { ref.current = node }
      hosts.current.set(key, ref)
    }
    return ref
  }, [])
  return useMemo(() => ({ previews, show, close, hostRef }), [previews, show, close, hostRef])
}

export default function AppChatPreview({ appId, chatId, hostRef, onOpenChat, onClose }) {
  const close = useCallback(() => onClose(appId), [onClose, appId])
  // A failed download shows a notice the owner can close, inside this pane.
  return <LazySurface label="app-chat-preview" onDismiss={close}>
    <BackgroundChatPreview chatId={chatId} hostRef={hostRef} onOpenChat={onOpenChat} onClose={close} />
  </LazySurface>
}
