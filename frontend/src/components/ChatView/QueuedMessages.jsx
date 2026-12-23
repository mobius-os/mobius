import { useRef, useState } from 'react'
import {
  ArrowRotateCw,
  ArrowUp,
  ChevronRight,
  DoubleChevronRight,
  Paperclip,
  Pencil,
} from '@openai/apps-sdk-ui/components/Icon'
// The SDK set has no queue glyph.
import ListEnd from 'lucide-react/dist/esm/icons/list-end.mjs'
import { stripAugmentation } from './msgText.js'
import { cidOf } from './messageIdentity.js'
import { queuedHint, queuedHintMatters } from './queuedHint.js'
import { queuedFilesLabel, queuedPreview } from './queuedPreview.js'
import { RowDismissButton } from './RowDismissButton.jsx'
import {
  pointerSelectionChangedWithin,
  textSelectionSnapshot,
} from '../../lib/selectableTextControl.js'

/**
 * Queued-messages tray rendered above the chat input.
 *
 * One ordinary queued message is a single slim row. Two or more, or one the
 * owner must know more about (held, offline, rejected), get a header saying how many wait and
 * why. The header is tappable to collapse/expand the list: collapsed, it still
 * shows (so the user knows there are pending messages) but the items below are
 * hidden. Expanded by default.
 *
 * Each queued message is itself a collapsible row showing a truncated
 * first line. Click the row to expand and see the full content. The pencil
 * opens the message in the chat box (ChatInputBar's history), where Enter
 * saves it in the same queue position; while it is open there the row offers
 * Stop editing instead of the pencil (or "Saving…" while Enter's save runs),
 * and stays shown even when the tray is collapsed. The X cancels on a second
 * tap (DELETE the pending message on the backend), like the other foot rows.
 *
 * Visual model: one flat card of equal-height rows, sharing an inset, an icon
 * column and bare trailing controls. Lives between the chat list and the input
 * form. Empty queue → nothing rendered.
 */
export default function QueuedMessages({
  items, onCancel, onEditInComposer, inComposerCid = null, inComposerSaving = false, onStopEditing,
  onRetry, onSteerOne,
  steerActive, steerBusy = false, turnActive = false, online = true,
  restarting = false, onSendHeld, sharedGuest = false,
}) {
  const [expanded, setExpanded] = useState(() => new Set())
  const [collapsed, setCollapsed] = useState(false)
  const pointerSelectionRef = useRef(null)

  if (!items || items.length === 0) return null

  // The caption states the real reason these are waiting (see queuedHint).
  const rejectedCount = items.filter(msg => msg.recoveryAvailable).length
  const waiting = {
    turnActive, online, restarting, sharedGuest,
    held: items.filter(msg => msg.held).length, total: items.length,
  }
  const hint = rejectedCount
    ? `${rejectedCount} ${rejectedCount === 1 ? 'needs' : 'need'} attention — kept here`
    : queuedHint(waiting)
  const single = items.length === 1 && !rejectedCount && !onSendHeld && !queuedHintMatters(waiting)

  // Stable key: the row's `cid` (client-minted, or a `legacy-<ts>`
  // derivation for pre-cid rows). cid is minted once at compose time and
  // never changes across the optimistic→confirm ts update, so the row keeps
  // its expanded state instead of remounting under a new key.
  function keyOf(msg) {
    return cidOf(msg)
  }

  function toggle(key) {
    setExpanded(prev => {
      const next = new Set(prev)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      return next
    })
  }

  function toggleCollapsed() {
    setCollapsed(c => !c)
  }

  function onHdrKeyDown(e) {
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      toggleCollapsed()
    }
  }

  const itemsId = 'queued-items'
  // A collapsed tray still shows the row open in the chat box: with no strip
  // above the box, that row and its Stop editing are the edit's only cue and
  // its only touch exit.
  const shownItems = collapsed && !single ? items.filter(msg => keyOf(msg) === inComposerCid) : items

  return (
    <div
      className={`queued${single ? ' queued--single' : ''}`}
      role="list"
      aria-label="Queued messages"
    >
      {!single && <div className="queued__bar">
      <div
        className="queued__hdr"
        role="button"
        tabIndex={0}
        // Queued tray lives inside the composer footer. Keep textarea focus
        // on touch/mouse taps so expanding/collapsing the tray does not
        // collapse the soft keyboard mid-composition.
        onPointerDown={(e) => e.preventDefault()}
        onClick={toggleCollapsed}
        onKeyDown={onHdrKeyDown}
        aria-expanded={!collapsed}
        aria-controls={itemsId}
      >
        <ListEnd className="queued__icon" width={14} height={14} aria-hidden="true" />
        <span className="queued__count">
          {items.length} queued
        </span>
        {collapsed && shownItems.length > 0 && (
          <span className="chat__sr-only">, showing only the message in the chat box</span>
        )}
        <span className="queued__hint">
          {hint}
        </span>
        <ChevronRight className="chat__panel-chevron queued__chevron" width={12} height={12} aria-hidden="true" />
      </div>
      {onSendHeld && (
        // A Stop held the queue and nothing runs: send it as one turn. The
        // composer keeps its mic; an empty Enter sends the queue too.
        <button
          type="button"
          className="queued__action queued__send-held"
          onPointerDown={event => event.preventDefault()}
          onClick={onSendHeld}
          aria-label="Send queued messages"
          title="Send queued messages"
        >
          <ArrowUp width={16} height={16} aria-hidden="true" />
        </button>
      )}
      </div>}
      {shownItems.length > 0 && (
        <div id={itemsId} className="queued__items">
          {shownItems.map(msg => {
            const key = keyOf(msg)
            const text = stripAugmentation(msg.content || '')
            const isExpanded = expanded.has(key)
            const { preview, needsTruncation } = queuedPreview(text)
            const filesLabel = queuedFilesLabel(msg.attachments)
            const filesOnly = filesLabel && !text
            const MessageSurface = needsTruncation ? 'button' : 'div'
            const inComposer = inComposerCid === key
            const rejected = msg.recoveryAvailable

            return (
              <div
                key={key}
                className={`queued__row${isExpanded ? ' queued__row--expanded' : ''}${inComposer ? ' queued__row--in-composer' : ''}`}
                role="listitem"
              >
                <MessageSurface
                  type={needsTruncation ? 'button' : undefined}
                  className={`queued__toggle${needsTruncation ? '' : ' queued__toggle--static'}`}
                  onPointerDown={needsTruncation ? () => {
                    pointerSelectionRef.current = textSelectionSnapshot()
                  } : undefined}
                  onClick={needsTruncation ? (event) => {
                    const selectionBeforePointer = pointerSelectionRef.current
                    pointerSelectionRef.current = null
                    if (
                      event.detail !== 0
                      && pointerSelectionChangedWithin(
                        selectionBeforePointer,
                        event.currentTarget,
                      )
                    ) return
                    toggle(key)
                  } : undefined}
                  aria-expanded={needsTruncation ? isExpanded : undefined}
                  aria-label={needsTruncation
                    ? (isExpanded ? 'Collapse message' : 'Expand message')
                    : undefined}
                >
                  {single && <>
                    <ListEnd className="queued__icon" width={14} height={14} aria-hidden="true" />
                    <span className="chat__sr-only">{hint}: </span>
                  </>}
                  {(!filesOnly || rejected) && (
                    <span className="queued__text">
                      {isExpanded ? text : preview}
                      {rejected && <span className="queued__rejection" role="status">
                        Send rejected. Your message is kept here.
                      </span>}
                    </span>
                  )}
                  {filesLabel && (
                    <span
                      className={`queued__files${filesOnly ? ' queued__files--only' : ''}`}
                      title={filesOnly ? undefined : filesLabel}
                    >
                      <Paperclip width={14} height={14} aria-hidden="true" />
                      {filesOnly
                        ? <span className="queued__files-name">{filesLabel}</span>
                        : <>
                          <span aria-hidden="true">{msg.attachments.length}</span>
                          <span className="chat__sr-only">{filesLabel}</span>
                        </>}
                    </span>
                  )}
                  {needsTruncation && (
                    <ChevronRight className="chat__panel-chevron queued__chevron" width={12} height={12} aria-hidden="true" />
                  )}
                </MessageSurface>
                {rejected && (
                  <button
                    type="button"
                    className="queued__action"
                    onPointerDown={event => event.preventDefault()}
                    onClick={() => onRetry?.(cidOf(msg))}
                    aria-label="Retry this message"
                    title="Retry this message"
                  >
                    <ArrowRotateCw width={16} height={16} aria-hidden="true" />
                  </button>
                )}
                {steerActive && !rejected && !inComposer && (
                  // Per-row fast-forward (owner ask, 2026-07-17): the same
                  // double-chevron as the composer's steer button, in the
                  // queue actions' shared hit area — send exactly THIS
                  // message into the running turn now. Order is send · edit ·
                  // cancel (owner ask, 2026-08-21).
                  // Render it with the optimistic row so the action and
                  // cancel-X arrive together. An early tap waits for this
                  // row's queue write in ChatView before force-steering it.
                  // The row open in the chat box has none: it would send the
                  // saved text and ignore the edit there.
                  <button
                    type="button"
                    className="queued__action queued__steer"
                    onPointerDown={(e) => e.preventDefault()}
                    onTouchEnd={(e) => {
                      e.preventDefault()
                      onSteerOne?.(cidOf(msg))
                    }}
                    onClick={() => onSteerOne?.(cidOf(msg))}
                    aria-label="Send this queued message now"
                    title="Send now"
                    disabled={steerBusy}
                  >
                    <DoubleChevronRight width={16} height={16} aria-hidden="true" />
                  </button>
                )}
                {inComposer ? (
                  // The chat box holds this message; this returns it to the
                  // draft without saving (Esc on a keyboard).
                  // While its save runs the control says so and is disabled:
                  // stopping could not undo a save already sent.
                  <button
                    type="button"
                    className="queued__in-composer"
                    onPointerDown={(e) => e.preventDefault()}
                    // A keyboard press is a click with no pointer detail.
                    onClick={(event) => onStopEditing?.(event.detail === 0)}
                    title={inComposerSaving ? undefined : 'Back to your draft (Esc)'}
                    disabled={inComposerSaving}
                  >
                    {inComposerSaving ? 'Saving…' : 'Stop editing'}
                  </button>
                ) : (
                  <button
                    type="button"
                    className="queued__action queued__edit"
                    // Keep the composer focused; the chat box focuses itself
                    // inside this tap so iOS keeps the soft keyboard.
                    onPointerDown={(e) => e.preventDefault()}
                    onClick={() => onEditInComposer?.(cidOf(msg))}
                    aria-label="Edit queued message"
                    title={rejected ? 'Retry keeps the original message unchanged.' : 'Edit in the chat box'}
                    disabled={rejected}
                  >
                    <Pencil width={16} height={16} aria-hidden="true" />
                  </button>
                )}
                <RowDismissButton
                  label={rejected ? 'Discard local copy of this message' : 'Cancel queued message'}
                  confirmLabel={rejected ? 'Confirm discard local copy' : 'Confirm cancel queued message'}
                  resetKey={`${key}:${rejected ? 'discard' : 'cancel'}`}
                  onConfirm={() => onCancel?.(key)}
                  className="queued__action queued__cancel"
                  iconSize={16}
                />
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
