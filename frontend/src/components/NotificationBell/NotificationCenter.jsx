/* NotificationCenter owns the header's notification and search overlays so
   their local interaction never asks the workspace shell to render again. */
import {
  forwardRef,
  lazy,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from 'react'
import { createPortal } from 'react-dom'
import { useQueryClient } from '@tanstack/react-query'
import LazySurface from '../ErrorBoundary/LazySurface.jsx'
import GlobalSearchButton from '../GlobalSearch/GlobalSearchButton.jsx'
import NotificationBell from './NotificationBell.jsx'
import useNotificationCenter from './useNotificationCenter.js'
import { idleChunk, whenIdle } from '../../lib/idleChunk.js'
import { keepTypingFocus } from '../../lib/softKeyboard.js'
import { useOverlayHost } from '../ui/PaneHost.jsx'

// The search dialog is not needed to paint the shell, so it loads on first
// open. Its LazySurface renders in the body, as the dialog does, so the
// loading line and a failed-download notice sit at the top of the view rather
// than inside this small header box.
const GlobalSearch = lazy(() => import('../GlobalSearch/GlobalSearch.jsx'))
// Only an open bell tray needs its history UI; the bell and counts stay eager.
const tray = idleChunk(() => import('../NotificationsView/NotificationsView.jsx'))
const NotificationsView = tray.Component
// Never visible on first paint: fetch the shortcuts dialog only when opened.
const KeyboardShortcutsDialog = lazy(() => import('../KeyboardShortcuts/KeyboardShortcutsDialog.jsx'))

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
  // Search and its loading or failure notice span the whole workspace (PaneHost.jsx).
  const windowHost = useOverlayHost('window').host
  const queryClient = useQueryClient()
  const searchButtonRef = useRef(null)
  const [searchOpen, setSearchOpen] = useState(false)
  const [shortcutsOpen, setShortcutsOpen] = useState(false)
  const [updateNoticeSeen, setUpdateNoticeSeen] = useState(false)
  const {
    state: { open, displayed, unreadCount, newCount, sessionNotices, announcement },
    actions: { toggle, close, clearAll, dismiss, markRead, markAllRead, reconcile, onCreated, addNotice, runNoticeAction },
    meta: { rootRef, bellRef, trayRef },
  } = useNotificationCenter(queryClient)
  // A failed download is tried again, and reported, when the bell is opened.
  useEffect(() => { whenIdle(() => tray.load().catch(() => {})) }, [])

  const updateNoticeActive = updateAvailable && typeof onUpdateNow === 'function'
  const visibleNewCount = newCount + (
    updateNoticeActive && !updateNoticeSeen ? 1 : 0
  )

  useEffect(() => {
    if (!updateNoticeActive) {
      setUpdateNoticeSeen(false)
    } else if (displayed) {
      setUpdateNoticeSeen(true)
    }
  }, [displayed, updateNoticeActive])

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
    close,
  }), [addNotice, close, onCreated, openSearch, reconcile, toggleShortcuts])

  const toggleSearch = useCallback(() => {
    close()
    setShortcutsOpen(false)
    setSearchOpen(value => !value)
  }, [close])

  const toggleNotifications = useCallback(() => {
    setSearchOpen(false)
    setShortcutsOpen(false)
    toggle()
  }, [toggle])

  const applyUpdate = useCallback(() => {
    setUpdateNoticeSeen(true)
    close()
    onUpdateNow?.()
  }, [close, onUpdateNow])

  const deferUpdate = useCallback((event) => {
    setUpdateNoticeSeen(true)
    close()
    // A keyboard-activated tray action needs a focus return. A touch action
    // may have left focus in the chat's draft on purpose.
    if (event?.detail === 0 || rootRef.current?.contains(document.activeElement)) {
      bellRef.current?.focus()
    }
  }, [bellRef, close, rootRef])

  return (
    <div
      ref={rootRef}
      className="notification-center"
      onPointerDownCapture={(event) => {
        // Bell and tray actions must not steal an already-open phone keyboard
        // from the chat draft. Leave scrolling, selection, and keyboard
        // activation native; only a touch press on a control needs this.
        const control = event.target.closest?.('button, [role="button"]')
        if (
          control
          && (control === bellRef.current || control.closest('#notification-preview'))
          && document.activeElement?.closest('.chat__input')
        ) keepTypingFocus(event)
      }}
    >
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
        <LazySurface label="notification-preview" onDismiss={close}>
          <NotificationsView
            trayRef={trayRef}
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
          />
        </LazySurface>
      )}
      {searchOpen && (
        createPortal(
          <LazySurface label="global-search" onDismiss={() => setSearchOpen(false)}>
            <GlobalSearch
              onClose={() => setSearchOpen(false)}
              onOpenTarget={openTarget}
            />
          </LazySurface>,
          windowHost,
        )
      )}
      {shortcutsOpen && (
        createPortal(
          <LazySurface label="keyboard-shortcuts" onDismiss={() => setShortcutsOpen(false)}>
            <KeyboardShortcutsDialog
              commands={commands}
              onClose={() => setShortcutsOpen(false)}
            />
          </LazySurface>,
          windowHost,
        )
      )}
    </div>
  )
})

export default NotificationCenter
