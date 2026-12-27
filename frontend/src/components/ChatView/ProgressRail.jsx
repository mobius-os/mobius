/* ProgressRail renders the shared compact status sequence above the composer. */

import { useState } from 'react'
import { ChevronRight } from '@openai/apps-sdk-ui/components/Icon'
import FootRise from './FootRise.jsx'
import { RowDismissButton } from './RowDismissButton.jsx'

function ProgressStep({ item, expanded, onToggle, onClear, onAction }) {
  const accessibleLabel = item.ariaLabel || item.label
  const title = item.title || item.label
  const clearable = !!(item.clearable && onClear)
  const actionable = !!(item.actionLabel && onAction)
  const stepModifiers = `${item.current ? ' chat__progress-step--current' : ''}${
    item.expandable ? ' chat__progress-step--toggle' : ''
  }${
    item.tone ? ` chat__progress-step--${item.tone}` : ''
  }`
  const label = (
    <span className="chat__progress-step-label">
      {item.icon && <span className="chat__progress-identity" aria-hidden="true">{item.icon}</span>}
      {item.label}
    </span>
  )

  if (!item.expandable) {
    return (
      <span
        className={`chat__progress-step${stepModifiers}`}
        aria-current={item.current ? 'step' : undefined}
        title={title}
      >
        {label}
      </span>
    )
  }

  // When the item has sibling actions, the step is a wrapper holding the
  // toggle plus buttons — a button cannot nest inside the toggle button.
  const toggle = (
    <button
      type="button"
      className={(clearable || actionable)
        ? 'chat__progress-step--button chat__progress-step--toggle'
        : `chat__progress-step${stepModifiers} chat__progress-step--button`}
      aria-current={item.current ? 'step' : undefined}
      aria-expanded={expanded}
      aria-label={`${expanded ? 'Collapse' : 'Expand'}: ${accessibleLabel}`}
      title={expanded ? 'Collapse' : title}
      // Keep composer focus (and the soft keyboard) put when expanding.
      onPointerDown={(event) => event.preventDefault()}
      onClick={onToggle}
    >
      {label}
      <ChevronRight className="chat__panel-chevron" width={14} height={14} aria-hidden="true" />
    </button>
  )

  if (!clearable && !actionable) return toggle

  return (
    <span className={`chat__progress-step${stepModifiers} chat__progress-step--clearable`}>
      {toggle}
      {actionable && (
        <button
          type="button"
          className="chat__progress-action"
          onPointerDown={(event) => event.preventDefault()}
          onClick={() => onAction(item)}
          disabled={item.actionDisabled}
          aria-busy={item.actionDisabled || undefined}
          aria-label={item.actionAriaLabel || item.actionLabel}
          title={item.actionAriaLabel || item.actionLabel}
        >
          {item.actionIcon || item.actionLabel}
        </button>
      )}
      {clearable && (
        <RowDismissButton
          // Label text is item-supplied so the shared rail stays domain-neutral.
          label={item.clearLabel || 'Clear'}
          confirmLabel={item.clearConfirmLabel || 'Confirm clear'}
          resetKey={item.clearConfirmationKey}
          onConfirm={() => onClear(item)}
        />
      )}
    </span>
  )
}

export default function ProgressRail({
  items, ariaLabel, resetKey, onClearItem, onActionItem,
}) {
  const [detailsKey, setDetailsKey] = useState(null)
  const [detailsFor, setDetailsFor] = useState(resetKey)
  if (detailsFor !== resetKey) {
    setDetailsFor(resetKey)
    setDetailsKey(null)
  }
  if (!items.length) return null
  const detailItem = items.find(item => item.expandable)
  const errorItem = items.find(item => item.clearError || item.actionError)
  return (
    <div className="chat__progress-rail" role="group" aria-label={ariaLabel}>
      {/* Above the step that opens it (FootRise). */}
      {detailItem && <FootRise key={`${resetKey}:${detailItem.key}`} open={detailsKey === detailItem.key}
        onTapAway={() => setDetailsKey(null)}
        className="chat__progress-details">
        {detailItem.text && <p className="chat__progress-text">{detailItem.text}</p>}
        {detailItem.details}
      </FootRise>}
      {errorItem && (
        <div className="chat__progress-error" role="alert">
          {errorItem.clearError || errorItem.actionError}
        </div>
      )}
      {items.map(item => (
        <ProgressStep
          key={item.key}
          item={item}
          expanded={detailsKey === item.key}
          onToggle={() => setDetailsKey(current => (
            current === item.key ? null : item.key
          ))}
          onClear={item.clearable ? onClearItem : undefined}
          onAction={item.actionLabel ? onActionItem : undefined}
        />
      ))}
    </div>
  )
}
