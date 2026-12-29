import { Agent, Bell, Chat, Grid, SettingsSlider, X } from '@openai/apps-sdk-ui/components/Icon'
import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { notificationQueries } from '../../hooks/queries.js'
import { formatDateTime } from '../../lib/dateTimeFormat.js'
import {
  completeNotificationRecovery,
  notificationRecoveryAction,
  recoveryFailure,
  recoveryUnavailableLabel,
} from '../../lib/notificationRecovery.js'
import { parseNotificationTarget } from '../../lib/notificationTarget.js'
import {
  pointerSelectionChangedWithin,
  textSelectionSnapshot,
} from '../../lib/selectableTextControl.js'
import { formatRelativeTime, iconKindForSource, mergeNotificationRows, notificationButtons, notificationProgress } from './notificationsModel.js'
import ApprovalsScreen, { ApprovalsLine } from './ApprovalsScreen.jsx'
import './NotificationsView.css'

const ICONS = {
  system: SettingsSlider,
  agent: Agent,
  chat: Chat,
  app: Grid,
  default: Bell,
}

// Whether focus is still the panel's to move once a press is done: in it, or
// dropped to the page with the button that had it. A tap leaves it in the
// chat's draft on purpose while the keyboard is up (NotificationCenter).
function panelHasFocus() {
  const active = document.activeElement
  return !active || active === document.body || Boolean(active.closest('#notification-preview'))
}

// Where running work stands. It sits inside the row's own button, so it is
// spans, and a screen reader hears one sentence instead of every step.
function Progress({ steps, current }) {
  return (
    <span className="notifications__steps" role="img" aria-label={`Step ${current} of ${steps.length}: ${steps[current - 1]}`}>
      {steps.map((step, index) => (
        <span key={index} className={index + 1 < current ? 'is-done' : index + 1 === current ? 'is-now' : undefined}>{step}</span>
      ))}
    </span>
  )
}

// A deliberately small shell preview, not a new navigation world. TRUST:
// app-authored title/body stay plain text, app-authored icon URLs are ignored,
// and targets pass through the fail-closed shared parser before navigation.
export default function NotificationsView({
  active = false,
  trayRef,
  onOpenTarget,
  onClearAll,
  onDismiss,
  onMarkRead,
  onMarkAllRead,
  unreadCount = 0,
  onRecoveryAction,
  updateAvailable = false,
  onUpdateNow,
  onUpdateLater,
  sessionNotices = [],
  onNoticeAction,
}) {
  const queryClient = useQueryClient()
  const {
    data, isLoading, isError, isFetching, hasNextPage, fetchNextPage, isFetchingNextPage,
    isFetchNextPageError,
  } = notificationQueries.list.useQuery({ enabled: active })
  const historyRows = data?.pages.flat() ?? []
  const rows = mergeNotificationRows(historyRows, sessionNotices)
  const [now, setNow] = useState(() => Date.now())
  const pointerSelectionRef = useRef(null)
  const contentRef = useRef(null)
  const paginationRef = useRef(null)
  const [isClearing, setIsClearing] = useState(false)
  const [confirmClear, setConfirmClear] = useState(false)
  const [clearError, setClearError] = useState(false)
  const [isMarkingAll, setIsMarkingAll] = useState(false)
  const [markAllError, setMarkAllError] = useState(false)
  const [dismissState, setDismissState] = useState({})
  const [recoveryState, setRecoveryState] = useState({})
  // Null, or how the approvals screen was last opened or left: `focus` when
  // focus moves with it, and `sent` is what it closed itself after sending.
  const [approvals, setApprovals] = useState(null)

  // Relative labels are live information, not a one-time formatting pass.
  // Refreshing once a minute keeps an open preview from saying "now" forever.
  useEffect(() => {
    if (!active) return undefined
    setNow(Date.now())
    const timer = window.setInterval(() => setNow(Date.now()), 60_000)
    return () => window.clearInterval(timer)
  }, [active])

  useEffect(() => {
    if (!active) setConfirmClear(false)
  }, [active])

  useEffect(() => {
    // Paging during a refresh would cancel it and append to the old pages.
    if (
      !active || !hasNextPage || isFetching || isFetchNextPageError
      || !contentRef.current || !paginationRef.current
      || typeof IntersectionObserver === 'undefined'
    ) return undefined
    const observer = new IntersectionObserver((entries) => {
      if (entries.some(entry => entry.isIntersecting)) void fetchNextPage()
    }, { root: contentRef.current, rootMargin: '120px 0px', threshold: 0 })
    observer.observe(paginationRef.current)
    return () => observer.disconnect()
  }, [active, fetchNextPage, hasNextPage, isFetchNextPageError, isFetching])

  const handleClearAll = async () => {
    if (!rows.length || isClearing || !confirmClear) return
    setIsClearing(true)
    setClearError(false)
    try {
      await onClearAll()
      setConfirmClear(false)
    } catch {
      setClearError(true)
    } finally {
      setIsClearing(false)
    }
  }

  const handleRecovery = async (notification, action) => {
    if (!onRecoveryAction || recoveryState[notification.id] === 'working') return
    if (recoveryUnavailableLabel(action)) {
      setNow(Date.now())
      return
    }
    setRecoveryState(current => ({ ...current, [notification.id]: 'working' }))
    try {
      const completed = await onRecoveryAction(notification.id, action)
      if (completed?.cancelled) {
        // The owner backed out of a question recovering asked: offer it again.
        setRecoveryState(({ [notification.id]: _working, ...rest }) => rest)
        return
      }
      queryClient.setQueryData(notificationQueries.list.key, current => (
        completeNotificationRecovery(current, notification.id, completed.completedAt)
      ))
      setRecoveryState(current => ({ ...current, [notification.id]: 'done' }))
    } catch (error) {
      setRecoveryState(current => ({ ...current, [notification.id]: recoveryFailure(error) }))
    }
  }

  const handleDismiss = async (notificationId) => {
    if (!onDismiss || dismissState[notificationId] === 'working') return
    setDismissState(current => ({ ...current, [notificationId]: 'working' }))
    try {
      await onDismiss(notificationId)
    } catch {
      setDismissState(current => ({ ...current, [notificationId]: 'error' }))
    }
  }

  const handleMarkAllRead = async () => {
    if (!unreadCount || isMarkingAll || !onMarkAllRead) return
    setIsMarkingAll(true)
    setMarkAllError(false)
    try {
      await onMarkAllRead()
    } catch {
      setMarkAllError(true)
    } finally {
      setIsMarkingAll(false)
    }
  }

  if (approvals?.open) {
    return (
      <section id="notification-preview" className="notifications notifications--approvals" aria-labelledby="notification-preview-title">
        <ApprovalsScreen focusBack={approvals.focus} onOpenTarget={onOpenTarget}
          onSent={sent => setApprovals({ open: false, focus: panelHasFocus(), sent })}
          onBack={event => setApprovals({ open: false, focus: event.detail === 0 })} />
      </section>
    )
  }

  return (
    <section
      ref={trayRef}
      id="notification-preview"
      className="notifications"
      aria-labelledby="notification-preview-title"
    >
      <div className="notifications__header">
        <h2 id="notification-preview-title" className="notifications__title">
          Notifications
        </h2>
        <span className="notifications__header-actions">
          {unreadCount > 0 && (
            <button
              type="button"
              className="notifications__mark-all"
              onClick={handleMarkAllRead}
              disabled={isMarkingAll}
            >
              {isMarkingAll ? 'Marking…' : 'Mark all as read'}
            </button>
          )}
          {rows.length > 0 && !confirmClear && (
            <button
              type="button"
              className="notifications__clear"
              onClick={() => { setConfirmClear(true); setClearError(false) }}
              disabled={isClearing}
            >
              Clear all
            </button>
          )}
        </span>
      </div>
      <div className="notifications__content" ref={contentRef} aria-busy={isLoading || undefined}>
        <ApprovalsLine focusLine={approvals?.focus} sent={approvals?.sent} onOpenTarget={onOpenTarget} onOpen={event => setApprovals({ open: true, focus: event.detail === 0 })} />
        {confirmClear && (
          <div className="notifications__clear-confirm" role="group" aria-label="Confirm clear notifications">
            <div className="notifications__clear-confirm-copy">
              <strong>Clear history?</strong>
              <span>Active Undo stays; the rest is deleted.</span>
            </div>
            <div className="notifications__clear-confirm-actions">
              <button type="button" onClick={() => setConfirmClear(false)} disabled={isClearing}>
                Keep
              </button>
              <button type="button" className="notifications__clear-confirm-danger" onClick={handleClearAll} disabled={isClearing}>
                {isClearing ? 'Clearing…' : 'Clear history'}
              </button>
            </div>
          </div>
        )}
        {isError && !historyRows.length && (
          <p className="notifications__hint" role="alert">
            Couldn’t load notifications. They’ll retry automatically.
          </p>
        )}
        {clearError && (
          <p className="notifications__hint notifications__hint--error" role="alert">
            Couldn’t clear notifications. Try again when you’re online.
          </p>
        )}
        {markAllError && (
          <p className="notifications__hint notifications__hint--error" role="alert">
            Couldn’t mark notifications read. Try again when you’re online.
          </p>
        )}
        {!isLoading && !isError && rows.length === 0 && !updateAvailable && (
          <div className="notifications__empty">
            <Bell width={28} height={28} aria-hidden="true" />
            <p>Updates from your apps and agents will appear here.</p>
          </div>
        )}
        <ul className="notifications__list">
          {updateAvailable && (
            <li className="notifications__row-item">
              <div className="notifications__row notifications__row--update">
                <span className="notifications__row-icon" aria-hidden="true">
                  <SettingsSlider width={17} height={17} />
                </span>
                <span className="notifications__row-main">
                  <span className="notifications__row-title">
                    New shell ready.{' '}
                    <span className="notifications__update-badge">Update</span>
                  </span>
                  <span className="notifications__row-body">
                    Reload to use the latest interface changes.
                  </span>
                  <span className="notifications__update-actions">
                    <button
                      type="button"
                      className="notifications__update-action notifications__update-action--primary"
                      onClick={onUpdateNow}
                    >
                      Reload shell
                    </button>
                    <button
                      type="button"
                      className="notifications__update-action"
                      onClick={onUpdateLater}
                    >
                      Later
                    </button>
                  </span>
                </span>
              </div>
            </li>
          )}
          {rows.map((n) => {
            const nav = parseNotificationTarget(n.target)
            const recovery = notificationRecoveryAction(n)
            const progress = notificationProgress(n)
            const buttons = notificationButtons(n)
            const recoveryStatus = recoveryState[n.id]
            const unavailableLabel = recovery && (
              recoveryStatus === 'done' ? 'Restored' : (
                recoveryUnavailableLabel(recovery, now)
                || (recoveryStatus?.terminal ? recoveryStatus.message : null)
              )
            )
            const Icon = ICONS[iconKindForSource(n.source_type)] ?? ICONS.default
            const body = (
              <>
                <span className="notifications__row-icon" aria-hidden="true">
                  <Icon width={17} height={17} />
                </span>
                <span className="notifications__row-main">
                  <span className="notifications__row-head">
                    <span className="notifications__row-title">
                      {!n.read_at && <span className="notifications__unread-dot" aria-label="Unread" />}
                      {n.title}
                    </span>
                    <time
                      className="notifications__row-time"
                      dateTime={n.sent_at}
                    >
                      {formatRelativeTime(n.sent_at, now)}
                    </time>
                  </span>
                  {n.body ? (
                    <span className="notifications__row-body">{n.body}</span>
                  ) : null}
                  {progress ? <Progress {...progress} /> : null}
                  {n.sessionAction || n.actionStatus || n.actionError ? (
                    <span className="notifications__recovery">
                      {n.sessionAction ? (
                        <button
                          type="button"
                          className="notifications__recovery-action"
                          disabled={n.actionWorking}
                          onClick={() => onNoticeAction?.(n.id)}
                        >
                          {n.actionWorking ? 'Working…' : n.sessionAction.label}
                        </button>
                      ) : (
                        <span className="notifications__recovery-status" role="status">{n.actionStatus}</span>
                      )}
                      {n.actionError && <span className="notifications__recovery-error" role="alert">{n.actionError}</span>}
                    </span>
                  ) : null}
                  {recovery ? (
                    <span className="notifications__recovery">
                      {unavailableLabel ? (
                        <span className="notifications__recovery-status" role="status">
                          {unavailableLabel}
                        </span>
                      ) : (
                        <button
                          type="button"
                          className="notifications__recovery-action"
                          disabled={!onRecoveryAction}
                          // Not `disabled`: that drops the focus a question
                          // recovering asks returns here (handleRecovery
                          // ignores further presses).
                          aria-disabled={recoveryStatus === 'working' || undefined}
                          onClick={() => handleRecovery(n, recovery)}
                        >
                          {recoveryStatus === 'working' ? 'Restoring…' : recovery.title}
                        </button>
                      )}
                      {!unavailableLabel && (
                        <span className="notifications__recovery-deadline">
                          Expires: {formatDateTime(recovery.expiresAt)}
                        </span>
                      )}
                      {recoveryStatus?.message && !recoveryStatus.terminal && !unavailableLabel ? (
                        <span className="notifications__recovery-error" role="alert">
                          {recoveryStatus.message}
                        </span>
                      ) : null}
                    </span>
                  ) : null}
                </span>
              </>
            )
            const markOpened = () => {
              if (!n.read_at && onMarkRead) void onMarkRead(n.id).catch(() => {})
            }
            return (
              <li key={n.id} className={`notifications__row-item${!n.read_at ? ' notifications__row-item--unread' : ''}`}>
                <div className="notifications__row-shell">
                  {nav && !recovery ? (
                    <button
                      type="button"
                      className="notifications__row notifications__row--link"
                      onPointerDown={() => {
                        pointerSelectionRef.current = textSelectionSnapshot()
                      }}
                      onClick={(event) => {
                        const selectionBeforePointer = pointerSelectionRef.current
                        pointerSelectionRef.current = null
                        if (
                          event.detail !== 0
                          && pointerSelectionChangedWithin(
                            selectionBeforePointer,
                            event.currentTarget,
                          )
                        ) return
                        markOpened()
                        onOpenTarget?.(nav)
                      }}
                    >
                      {body}
                    </button>
                  ) : (
                    <div className={`notifications__row${n.variant === 'error' ? ' notifications__row--error' : ''}`}>{body}</div>
                  )}
                  {buttons.length ? (
                    <div className="notifications__buttons">
                      {buttons.map((button, index) => (
                        <button key={index} type="button" className="notifications__recovery-action"
                          onClick={() => { markOpened(); onOpenTarget?.(button.nav) }}>{button.title}</button>
                      ))}
                    </div>
                  ) : null}
                  <button
                    type="button"
                    className="notifications__dismiss"
                    aria-label={`Dismiss ${n.title}`}
                    title="Dismiss notification"
                    disabled={!onDismiss || dismissState[n.id] === 'working'}
                    onClick={() => handleDismiss(n.id)}
                  >
                    <X width={16} height={16} aria-hidden="true" />
                  </button>
                </div>
                {dismissState[n.id] === 'error' && (
                  <p className="notifications__dismiss-error" role="alert">
                    Couldn’t dismiss this notification. Try again.
                    <button type="button" onClick={() => handleDismiss(n.id)}>Try again</button>
                  </p>
                )}
              </li>
            )
          })}
        </ul>
        {hasNextPage && (
          <div className="notifications__pagination" ref={paginationRef} aria-busy={isFetchingNextPage || undefined}>
            {isFetchNextPageError && (
              <div className="notifications__pagination-error" role="alert">
                <span>Couldn’t load older notifications.</span>
                <button type="button" onClick={() => fetchNextPage()}>Try again</button>
              </div>
            )}
            {typeof IntersectionObserver === 'undefined' && !isFetchNextPageError && (
              <button type="button" className="notifications__load-more" onClick={() => fetchNextPage()}>
                Load older notifications
              </button>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
