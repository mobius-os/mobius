/* NotificationCenter owns the header's notification and search overlays so
   their local interaction never asks the workspace shell to render again. */
import {
  forwardRef,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from 'react'
import { useQueryClient } from '@tanstack/react-query'
import GlobalSearchButton from '../GlobalSearch/GlobalSearchButton.jsx'
import NotificationBell from './NotificationBell.jsx'
import useNotificationCenter from './useNotificationCenter.js'

// These dialogs are never visible on first paint. Keep the bell, search
// trigger and event actions eager; fetch each dialog only when opened.
const GlobalSearch = lazy(() => import('../GlobalSearch/GlobalSearch.jsx'))
const KeyboardShortcutsDialog = lazy(() => import('../KeyboardShortcuts/KeyboardShortcutsDialog.jsx'))
const NotificationsView = lazy(() => import('../NotificationsView/NotificationsView.jsx'))

const NotificationCenter = forwardRef(function NotificationCenter(
  {
    commands,
    onOpenTarget,
    onRecoveryAction,
    updateAvailable = false,
    onUpdateNow,
  },
  eventActionsRef,
) {
  const queryClient = useQueryClient()
  const searchButtonRef = useRef(null)
  const [searchOpen, setSearchOpen] = useState(false)
  const [shortcutsOpen, setShortcutsOpen] = useState(false)
  const [updateNoticeSeen, setUpdateNoticeSeen] = useState(false)
  const {
    state: { open, unreadCount, newCount, sessionNotices, announcement },
    actions: { toggle, close, clearAll, dismiss, markRead, markAllRead, reconcile, onCreated, addNotice, runNoticeAction },
    meta: { rootRef, bellRef },
  } = useNotificationCenter(queryClient)
  const updateNoticeActive = updateAvailable && typeof onUpdateNow === 'function'
  const visibleNewCount = newCount + (
    updateNoticeActive && !updateNoticeSeen ? 1 : 0
  )

  useEffect(() => {
    if (!updateNoticeActive) {
      setUpdateNoticeSeen(false)
    } else if (open) {
      setUpdateNoticeSeen(true)
    }
  }, [open, updateNoticeActive])

  const openTarget = useCallback((target) => {
    close()
    setSearchOpen(false)
    setShortcutsOpen(false)
    onOpenTarget?.(target)
  }, [close, onOpenTarget])

  const openSearch = useCallback(() => {
    close()
    setShortcutsOpen(false)
    setSearchOpen(true)
  }, [close])

  const toggleShortcuts = useCallback(() => {
    close()
    setSearchOpen(false)
    setShortcutsOpen(value => !value)
  }, [close])

  // System events and the shell command dispatcher stay narrow nudges while
  // all interactive overlay state remains local to this component.
  useImperativeHandle(eventActionsRef, () => ({
    reconcile,
    onCreated,
    openSearch,
    toggleShortcuts,
    addNotice,
  }), [addNotice, onCreated, openSearch, reconcile, toggleShortcuts])

  const toggleSearch = useCallback(() => {
    close()
    setShortcutsOpen(false)
    setSearchOpen(value => !value)
  }, [close])

  const toggleNotifications = useCallback(() => {
    setSearchOpen(false)
    setShortcutsOpen(false)
    if (updateNoticeActive) setUpdateNoticeSeen(true)
    toggle()
  }, [toggle, updateNoticeActive])

  const applyUpdate = useCallback(() => {
    setUpdateNoticeSeen(true)
    close()
    onUpdateNow?.()
  }, [close, onUpdateNow])

  const deferUpdate = useCallback(() => {
    setUpdateNoticeSeen(true)
    close()
    bellRef.current?.focus()
  }, [bellRef, close])

  return (
    <div ref={rootRef} className="notification-center">
      <span className="notification-center__announcement" role="status" aria-live="polite" aria-atomic="true">
        {announcement && <span key={announcement.id}>{announcement.title}</span>}
      </span>
      <GlobalSearchButton
        buttonRef={searchButtonRef}
        active={searchOpen}
        onClick={toggleSearch}
      />
      <NotificationBell
        buttonRef={bellRef}
        newCount={visibleNewCount}
        active={open}
        onClick={toggleNotifications}
      />
      {open && (
        <Suspense fallback={null}><NotificationsView
          active
          onOpenTarget={openTarget}
          onClearAll={clearAll}
          onDismiss={dismiss}
          onMarkRead={markRead}
          onMarkAllRead={markAllRead}
          unreadCount={unreadCount}
          onRecoveryAction={onRecoveryAction}
          updateAvailable={updateNoticeActive}
          onUpdateNow={applyUpdate}
          onUpdateLater={deferUpdate}
          sessionNotices={sessionNotices}
          onNoticeAction={runNoticeAction}
        /></Suspense>
      )}
      {searchOpen && (
        <Suspense fallback={null}><GlobalSearch
          onClose={() => setSearchOpen(false)}
          onOpenTarget={openTarget}
        /></Suspense>
      )}
      {shortcutsOpen && (
        <Suspense fallback={null}><KeyboardShortcutsDialog
          commands={commands}
          onClose={() => setShortcutsOpen(false)}
        /></Suspense>
      )}
    </div>
  )
})

export default NotificationCenter
