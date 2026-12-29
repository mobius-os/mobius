/* @mobius/ui feedback: Toast (ToastProvider + useToast), Banner, Alert,
   Spinner, Skeleton, ProgressBar, EmptyState, ErrorState, LoadingState. */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Archive, ExclamationMarkCircle, X } from '@openai/apps-sdk-ui/components/Icon'
import { cx, useIsoLayoutEffect } from './internal.js'

export function Spinner({ size = 20, label = 'Loading', className, style, ...rest }) {
  return (
    <span className={cx('m-spinner', className)} style={{ '--m-spinner': `${size}px`, ...style }}
      role={label ? 'status' : undefined} aria-label={label || undefined} aria-hidden={label ? undefined : 'true'} {...rest} />
  )
}

export function Skeleton({ width = '100%', height = 16, radius, className, style, ...rest }) {
  return <span className={cx('m-skeleton', className)} aria-hidden="true" style={{ width, height, borderRadius: radius, ...style }} {...rest} />
}

/* value 0–100, or no value for "working, length unknown". A share of a total
   that is still 0 is not a number, so it is unknown too. */
export function ProgressBar({ value, label = 'Progress', className, ...rest }) {
  const known = Number.isFinite(value)
  const pct = known ? Math.max(0, Math.min(100, value)) : undefined
  return (
    <div className={cx('m-progress', className)} role="progressbar" aria-label={label}
      aria-valuemin={known ? 0 : undefined} aria-valuemax={known ? 100 : undefined} aria-valuenow={known ? Math.round(pct) : undefined}
      data-indeterminate={known ? undefined : ''} {...rest}>
      <div className="m-progress__bar" style={{ width: known ? `${pct}%` : undefined }} />
    </div>
  )
}

/* tone: info (default) | success | warning | danger. The dot repeats the
   tone; the title says it in words. */
export function Alert({ tone = 'info', title, children, actions, className, ...rest }) {
  return (
    <div className={cx('m-alert', className)} data-tone={tone} role={tone === 'danger' ? 'alert' : 'status'} {...rest}>
      <span className="m-alert__mark" aria-hidden="true" />
      <div className="m-alert__text">
        {title ? <p className="m-alert__title">{title}</p> : null}
        {children ? <div className="m-alert__body">{children}</div> : null}
        {actions ? <div className="m-alert__actions">{actions}</div> : null}
      </div>
    </div>
  )
}

/* A full-width line at the top of the app (offline, read-only, update). */
export function Banner({ tone = 'info', children, action, onDismiss, dismissLabel = 'Dismiss', className, ...rest }) {
  return (
    <div className={cx('m-banner', className)} data-tone={tone} role="status" {...rest}>
      <span className="m-alert__mark" aria-hidden="true" />
      <div className="m-alert__text">{children}</div>
      {action}
      {onDismiss ? (
        <button type="button" className="m-btn" data-variant="ghost" data-size="sm" data-icon-only="" aria-label={dismissLabel} onClick={onDismiss}>
          <X aria-hidden="true" />
        </button>
      ) : null}
    </div>
  )
}

function StateBlock({ icon, title, children, actions, tone, className, ...rest }) {
  return (
    <div className={cx('m-state', className)} data-tone={tone} {...rest}>
      {icon !== null ? <span className="m-state__mark" aria-hidden="true">{icon}</span> : null}
      {title ? <h3 className="m-state__title">{title}</h3> : null}
      {children ? <p className="m-state__body">{children}</p> : null}
      {actions ? <div className="m-state__actions">{actions}</div> : null}
    </div>
  )
}

/* Empty: say what is missing and the one action that fills it. Never the
   Sparkle: in Möbius that mark means the agent is thinking. */
export function EmptyState({ icon = <Archive />, title = 'Nothing here yet', children, actions, ...rest }) {
  return <StateBlock icon={icon} title={title} actions={actions} {...rest}>{children}</StateBlock>
}

/* Error: what went wrong in plain words and Try again. */
export function ErrorState({ title = 'Something went wrong', children, onRetry, retryLabel = 'Try again', actions, ...rest }) {
  return (
    <StateBlock icon={<ExclamationMarkCircle />} tone="danger" role="alert" title={title} {...rest}
      actions={onRetry || actions ? <>{onRetry ? <button type="button" className="m-btn" onClick={onRetry}>{retryLabel}</button> : null}{actions}</> : null}>
      {children}
    </StateBlock>
  )
}

export function LoadingState({ label = 'Loading…', className, ...rest }) {
  return (
    <div className={cx('m-state', className)} role="status" aria-live="polite" {...rest}>
      <Spinner size={24} label="" />
      <p className="m-state__body">{label}</p>
    </div>
  )
}

/* Toasts: one region per app, polite, at the bottom above the navigation.
   const toast = useToast(); toast.show('Saved', { tone: 'success', action: { label: 'Undo', onClick } }) */
const ToastContext = createContext(null)

/* An open <dialog> covers the page and makes it inert, toasts included, so
   they move into it while it is open. */
function openDialog() {
  return document.activeElement?.closest('dialog[open]') || [...document.querySelectorAll('dialog[open]')].at(-1) || null
}

/* Someone is reading the toasts or about to press one. A touch screen keeps
   :hover after a tap, so it counts only with a real pointer. */
function inUse(region) {
  if (!region) return false
  return region.contains(document.activeElement) || (window.matchMedia('(hover: hover)').matches && region.matches(':hover'))
}

export function ToastProvider({ children, duration = 4000 }) {
  const [items, setItems] = useState([])
  const [dialog, setDialog] = useState(null)
  const timers = useRef(new Map())
  const region = useRef(null)
  const dismiss = useCallback((id) => {
    setItems((list) => list.filter((t) => t.id !== id))
    clearTimeout(timers.current.get(id)); timers.current.delete(id)
  }, [])
  // Asked when a toast's time is up, not kept from events: a toast that leaves
  // under the pointer or with focus in it says no leave and no blur.
  const wait = useCallback((id, timeout) => {
    clearTimeout(timers.current.get(id))
    if (timeout) timers.current.set(id, setTimeout(() => (inUse(region.current) ? wait(id, 1000) : dismiss(id)), timeout))
  }, [dismiss])
  const show = useCallback((text, { tone, action, timeout = duration } = {}) => {
    const id = Math.random().toString(36).slice(2)
    setItems((list) => [...list.slice(-2), { id, text, tone, action }])
    wait(id, timeout)
    return id
  }, [wait, duration])
  useEffect(() => {
    const running = timers.current
    return () => running.forEach((timer) => clearTimeout(timer))
  }, [])
  const any = items.length > 0
  useIsoLayoutEffect(() => {
    if (!any) return undefined
    const follow = () => setDialog(openDialog())
    follow()
    const watch = new MutationObserver(follow)
    watch.observe(document.body, { subtree: true, childList: true, attributes: true, attributeFilter: ['open'] })
    return () => watch.disconnect()
  }, [any])
  const api = useMemo(() => ({ show, dismiss }), [show, dismiss])
  const stack = (
    <div ref={region} className="m-toasts" role="region" aria-label="Notifications" aria-live="polite">
      {items.map((t) => (
        <div key={t.id} className="m-toast" data-tone={t.tone} role={t.tone === 'danger' ? 'alert' : 'status'}>
          <span className="m-toast__mark" aria-hidden="true" />
          <span className="m-toast__text">{t.text}</span>
          {t.action ? <button type="button" className="m-btn" data-variant="ghost" data-size="sm" onClick={() => { t.action.onClick?.(); dismiss(t.id) }}>{t.action.label}</button> : null}
          <button type="button" className="m-btn" data-variant="ghost" data-size="sm" data-icon-only="" aria-label="Dismiss" onClick={() => dismiss(t.id)}><X aria-hidden="true" /></button>
        </div>
      ))}
    </div>
  )
  return (
    <ToastContext.Provider value={api}>
      {children}
      {dialog ? createPortal(stack, dialog) : stack}
    </ToastContext.Provider>
  )
}
export function useToast() {
  const ctx = useContext(ToastContext)
  if (!ctx) throw new Error('useToast needs <ToastProvider> (AppShell apps wrap their root in it).')
  return ctx
}
export function Toast({ tone, children, onDismiss }) {
  return (
    <div className="m-toast" data-tone={tone} role="status" style={{ position: 'static' }}>
      <span className="m-toast__mark" aria-hidden="true" />
      <span className="m-toast__text">{children}</span>
      {onDismiss ? <button type="button" className="m-btn" data-variant="ghost" data-size="sm" data-icon-only="" aria-label="Dismiss" onClick={onDismiss}><X aria-hidden="true" /></button> : null}
    </div>
  )
}
