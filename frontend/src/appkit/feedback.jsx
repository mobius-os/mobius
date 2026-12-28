/* @mobius/ui feedback: Spinner, Alert, EmptyState, ErrorState, LoadingState.
   */
import { Archive, ExclamationMarkCircle } from '@openai/apps-sdk-ui/components/Icon'
import { cx } from './internal.js'

export function Spinner({ size = 20, label = 'Loading', className }) {
  return (
    <span className={cx('m-spinner', className)} style={{ '--m-spinner': `${size}px` }}
      role={label ? 'status' : undefined} aria-label={label || undefined} aria-hidden={label ? undefined : 'true'} />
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
