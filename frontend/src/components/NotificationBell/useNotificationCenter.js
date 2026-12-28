import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../../api/client.js'
import { notificationQueries } from '../../hooks/queries.js'
import useSessionNotices from './useSessionNotices.js'

// Drop rows the server has confirmed gone from the loaded pages at once; the
// refresh that follows stays authoritative and can only be slower or fail.
function removeHistoryRows(queryClient, isRemoved) {
  queryClient.setQueryData(notificationQueries.list.key, history => history && {
    ...history,
    pages: history.pages.map(page => page.filter(row => !isRemoved(row))),
  })
}

// The bell keeps history current while the tray is closed, and each refresh
// asks for every loaded page, so a closed tray keeps only the first one.
async function keepFirstHistoryPage(queryClient) {
  const { key } = notificationQueries.list
  const loaded = queryClient.getQueryData(key)?.pages.length
  if (!(loaded > 1 || queryClient.isFetching({ queryKey: key }))) return
  // A fetch under way would write every page back.
  await queryClient.cancelQueries({ queryKey: key })
  queryClient.setQueryData(key, history => history && {
    pages: history.pages.slice(0, 1),
    pageParams: history.pageParams.slice(0, 1),
  })
  await notificationQueries.list.invalidate(queryClient)
}

// Owns the small amount of state behind the shell notification preview. Keeping
// this out of Shell is deliberate: notifications can grow into an app later
// without making navigation, workspace, or pane state aware of that product UI.
export default function useNotificationCenter(queryClient) {
  const [open, setOpen] = useState(false)
  const [trayMounted, setTrayMounted] = useState(false)
  // Opening the bell may only show a lazy fallback. Only the tray itself
  // can acknowledge notices, once its DOM is attached.
  const displayed = open && trayMounted
  const trayRef = useCallback(node => setTrayMounted(Boolean(node)), [])
  const rootRef = useRef(null)
  const bellRef = useRef(null)

  const unreadQuery = notificationQueries.unreadCount.useQuery()
  const newQuery = notificationQueries.newCount.useQuery()
  // Read before the tray opens and kept current while it is closed, so the
  // approvals line and the newest notifications are there from the first frame
  // and nothing pushes them down.
  notificationQueries.approvals.useQuery()
  notificationQueries.list.useQuery()
  const session = useSessionNotices(displayed)
  const unreadCount = (unreadQuery.data ?? 0) + session.unreadCount
  const newCount = (newQuery.data ?? 0) + session.newCount

  const acknowledgeNew = useCallback(async () => {
    await queryClient.cancelQueries({ queryKey: notificationQueries.newCount.key })
    queryClient.setQueryData(notificationQueries.newCount.key, 0)
    try {
      await api.notifications.seenAll()
    } finally {
      await notificationQueries.newCount.invalidate(queryClient)
    }
  }, [queryClient])

  const markAllRead = useCallback(async () => {
    const noticeIds = session.rows.map(row => row.id)
    await api.notifications.readAll()
    session.markRead(noticeIds)
    await Promise.all([
      notificationQueries.list.invalidate(queryClient),
      notificationQueries.unreadCount.invalidate(queryClient),
      notificationQueries.newCount.invalidate(queryClient),
    ])
  }, [queryClient, session.markRead, session.rows])

  const markRead = useCallback(async (notificationId) => {
    if (session.rows.some(row => row.id === notificationId)) {
      session.markRead([notificationId])
      return
    }
    await api.notifications.read(notificationId)
    await Promise.all([
      notificationQueries.list.invalidate(queryClient),
      notificationQueries.unreadCount.invalidate(queryClient),
      notificationQueries.newCount.invalidate(queryClient),
    ])
  }, [queryClient, session.markRead, session.rows])

  const clearAll = useCallback(async () => {
    // Arrivals during the remote sweep belong to the next history.
    const noticeIds = session.rows.map(row => row.id)
    await api.notifications.clearAll()
    session.clearAll(noticeIds)
    // Rows with actions may be Undo receipts the server keeps; the refresh decides.
    removeHistoryRows(queryClient, row => !row.actions?.length)
    await Promise.all([
      notificationQueries.list.invalidate(queryClient),
      notificationQueries.unreadCount.invalidate(queryClient),
      notificationQueries.newCount.invalidate(queryClient),
    ])
  }, [session.clearAll, session.rows, queryClient])

  const dismiss = useCallback(async (notificationId) => {
    if (session.rows.some(row => row.id === notificationId)) {
      session.dismiss(notificationId)
      return
    }
    await api.notifications.dismiss(notificationId)
    removeHistoryRows(queryClient, row => row.id === notificationId)
    // Refresh in place: resetting discards every page and flashes the loader.
    await notificationQueries.list.invalidate(queryClient)
    notificationQueries.unreadCount.invalidate(queryClient)
    notificationQueries.newCount.invalidate(queryClient)
  }, [session.dismiss, queryClient, session.rows])

  useEffect(() => {
    if (!open) return undefined
    const onPointerDown = (event) => {
      if (!rootRef.current?.contains(event.target)) setOpen(false)
    }
    const onKeyDown = (event) => {
      // A dialog over the tray (recovering a project may ask) took this one.
      if (event.key !== 'Escape' || event.defaultPrevented) return
      setOpen(false)
      bellRef.current?.focus()
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
      void keepFirstHistoryPage(queryClient)
    }
  }, [open, queryClient])

  useEffect(() => {
    if (displayed) void acknowledgeNew().catch(() => {})
  }, [displayed, acknowledgeNew])

  const toggle = useCallback(() => setOpen(value => !value), [])
  const close = useCallback(() => setOpen(false), [])
  const reconcile = useCallback(() => {
    notificationQueries.unreadCount.invalidate(queryClient)
    notificationQueries.newCount.invalidate(queryClient)
    notificationQueries.list.invalidate(queryClient)
  }, [queryClient])
  const onCreated = useCallback(() => {
    notificationQueries.unreadCount.invalidate(queryClient)
    notificationQueries.list.invalidate(queryClient)
    notificationQueries.newCount.invalidate(queryClient)
    if (displayed) void acknowledgeNew().catch(() => {})
  }, [displayed, acknowledgeNew, queryClient])

  return {
    state: { open, displayed, unreadCount, newCount, sessionNotices: session.rows, announcement: session.announcement },
    actions: { toggle, close, clearAll, dismiss, markRead, markAllRead, reconcile, onCreated, addNotice: session.addNotice, runNoticeAction: session.runAction },
    meta: { rootRef, bellRef, trayRef },
  }
}
