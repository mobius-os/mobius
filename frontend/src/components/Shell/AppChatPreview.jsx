/* A chat an app asked to preview (`moebius:open-chat` with `preview: true`),
   read in the integrated chat panel inside that app's own pane: docked beside
   the app in a wide pane, or a sheet over a narrow one. One preview per app;
   it closes on Close, Open chat, or when the app leaves the screen, so a
   hidden app never keeps reading a chat. */
import { lazy, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'

// The chat renderer loads only when a preview actually opens.
const BackgroundChatPreview = lazy(() => import('../ChatView/BackgroundChatPreview.jsx'))

/** The read-only chat preview (Settings' update repair, an app's chat), with
 *  its deferred code. A failed download shows a notice that closes the
 *  preview, in the pane it opened in, rather than reaching the shell's
 *  top-level error boundary. Props go to BackgroundChatPreview. */
export function ChatPreviewSurface({ label, hostRef, onClose, ...props }) {
  // A pane that mounts together with its preview (an app pane moved to a new
  // layout) attaches its element only after this commit, so the panel waits
  // for it rather than portalling into nothing.
  const [hostReady, setHostReady] = useState(false)
  useEffect(() => { setHostReady(!!hostRef.current) }, [hostRef])
  return <LazySurface label={label} onDismiss={onClose}>
    {hostReady && <BackgroundChatPreview {...props} hostRef={hostRef} onClose={onClose} />}
  </LazySurface>
}

// `previews` maps an app id (as a string) to the chat id it is previewing.
export function showAppChatPreview(previews, appId, chatId) {
  const key = String(appId)
  return previews[key] === chatId ? previews : { ...previews, [key]: chatId }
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
  // An app that left the screen before its request settled (an
  // open-existing-chat check is async) gets no preview, so none pops up when
  // it returns. Returns whether the preview was shown.
  const show = useCallback((appId, chatId) => {
    if (!visibleAppIdsRef.current.has(String(appId))) return false
    setPreviews(current => showAppChatPreview(current, appId, chatId))
    return true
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
  return <ChatPreviewSurface label="app-chat-preview" chatId={chatId} hostRef={hostRef}
    onOpenChat={onOpenChat} onClose={close} />
}
