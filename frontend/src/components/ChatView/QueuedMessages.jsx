import { useLayoutEffect, useState } from 'react'
import {
  ArrowRotateCw,
  ArrowUp,
  DoubleChevronRight,
  Paperclip,
  Pencil,
} from '@openai/apps-sdk-ui/components/Icon'
// The SDK set has no queue glyph.
import ListEnd from 'lucide-react/dist/esm/icons/list-end.mjs'
import Attachments from './Attachments.jsx'
import FootRise from './FootRise.jsx'
import { stripAugmentation } from './msgText.js'
import { cidOf } from './messageIdentity.js'
import PersonPicture from '../ui/PersonPicture.jsx'
import { queuedHint, queuedHintMatters } from './queuedHint.js'
import { queuedFilesLabel, queuedPreview } from './queuedPreview.js'
import { RowDismissButton } from './RowDismissButton.jsx'
import { OWNER_VIEWER, queuedAuthorship } from './chatPeople.js'

// Whether the row's own width cuts its one line short. Only the browser knows:
// it depends on the screen, the font and the buttons beside it. Returns the ref
// for the text and the answer; the node is state because the text gets a new
// one when its line becomes a button.
function useCutShort(text) {
  const [node, setNode] = useState(null)
  const [cut, setCut] = useState(false)
  useLayoutEffect(() => {
    if (!node || typeof ResizeObserver === 'undefined') return undefined
    const measure = () => setCut(node.scrollWidth > node.clientWidth)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(node)
    return () => observer.disconnect()
  }, [node, text])
  return [setNode, cut]
}

/* One queued message: a line with its beginning and its actions. Whatever that
   line cannot show (more text, its files) opens above it, across the full
   width; the line then offers to close it in the same place. */
function QueuedRow({
  msg, chatId, number, single, hint, inComposer, inComposerSaving, onStopEditing,
  steerActive: steerOffered, steerBusy, onSteerOne, onRetry, onEditInComposer, onCancel, viewer,
}) {
  const [open, setOpen] = useState(false)
  // In a shared chat: whose row this is, and whether this viewer may change it.
  const { label: author, mayEdit, mayCancel } = queuedAuthorship(msg, viewer)
  // A guest never sends queued rows into the running turn (the server
  // refuses their force-steer); the owner may send any row now.
  const steerActive = steerOffered && viewer?.role !== 'guest'
  const key = cidOf(msg)
  const text = stripAugmentation(msg.content || '')
  const { preview, multiline } = queuedPreview(text)
  const filesLabel = queuedFilesLabel(msg.attachments)
  const filesOnly = filesLabel && !text
  const rejected = msg.recoveryAvailable
  const [textRef, cut] = useCutShort(preview)
  const moreText = cut || multiline
  const canOpen = moreText || !!filesLabel
  // Wide enough again, it does not come back open when the screen narrows.
  if (open && !canOpen) setOpen(false)
  const Line = canOpen ? 'button' : 'div'

  return (
    <div
      className={`queued__row${inComposer ? ' queued__row--in-composer' : ''}`}
      role="listitem"
    >
      <FootRise open={open} onTapAway={() => setOpen(false)}>
        <div className="queued__full">
          {/* Files first, as in the chat. */}
          {filesLabel && <Attachments attachments={msg.attachments} chatId={chatId} messageCid={key} pending />}
          {moreText && <p className="queued__full-text">{text}</p>}
        </div>
      </FootRise>
      <div className="queued__line">
        <Line
          className={`queued__toggle${canOpen ? '' : ' queued__toggle--static'}`}
          {...(canOpen ? {
            type: 'button',
            // Keep composer focus (and the soft keyboard) put when opening.
            onPointerDown: event => event.preventDefault(),
            onClick: () => setOpen(!open),
            'aria-expanded': open,
          } : {})}
        >
          {single
            ? <ListEnd className="queued__icon" width={14} height={14} aria-hidden="true" />
            : <span className="queued__number" aria-hidden="true">{number}</span>}
          {single && <span className="chat__sr-only">{hint}: </span>}
          {(!filesOnly || rejected) && (
            <span className="queued__summary">
              {author && (author.startsWith('@')
                ? <PersonPicture className="queued__author-picture" handle={author} chatId={chatId} />
                : <span className="queued__author">{author}</span>)}
              {text && <span ref={textRef} className={`queued__text${open && moreText ? ' queued__text--repeated' : ''}`}>{preview}</span>}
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
        </Line>
        {rejected && (
          <button
            type="button"
            className="queued__action"
            onPointerDown={event => event.preventDefault()}
            onClick={() => onRetry?.(cidOf(msg))}
            aria-label="Retry this message"
            title="Retry this message"
          >
            <ArrowRotateCw width={15} height={15} aria-hidden="true" />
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
            <DoubleChevronRight width={15} height={15} aria-hidden="true" />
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
        ) : mayEdit && (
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
            <Pencil width={15} height={15} aria-hidden="true" />
          </button>
        )}
        {mayCancel && <RowDismissButton
          label={rejected ? 'Discard local copy of this message' : 'Cancel queued message'}
          confirmLabel={rejected ? 'Confirm discard local copy' : 'Confirm cancel queued message'}
          resetKey={`${key}:${rejected ? 'discard' : 'cancel'}`}
          onConfirm={() => onCancel?.(key)}
          className="queued__action queued__cancel"
          iconSize={15}
        />}
      </div>
    </div>
  )
}

/**
 * Queued-messages tray rendered above the chat input.
 *
 * One ordinary queued message is a single line, the same height and shape as
 * the Goal and Waiting rows above it. Two or more show only a line saying how
 * many wait and why; tapping it opens and closes the list above it. One the
 * owner must know more about (held, offline, rejected) has that line too, with
 * its message listed.
 *
 * A message whose line does not show all of it opens to its full text and
 * files. The pencil opens it in the chat box (ChatInputBar's history), where
 * Enter saves it in the same queue position; while it is open there the row
 * offers Stop editing instead of the pencil (or "Saving…" while Enter's save
 * runs), and stays shown even when the list is closed. The X cancels on a
 * second tap (DELETE the pending message on the backend), like the other foot
 * rows.
 *
 * Like every foot row, the list and each message open upward (FootRise), so
 * the line that was tapped stays under the finger. Empty queue → nothing.
 */
export default function QueuedMessages({
  items, chatId, onCancel, onEditInComposer, inComposerCid = null, inComposerSaving = false, onStopEditing,
  onRetry, onSteerOne,
  steerActive, steerBusy = false, turnActive = false, online = true,
  restarting = false, onSendHeld, sharedGuest = false, viewer = OWNER_VIEWER,
}) {
  const [keptCid, setKeptCid] = useState(null)
  // The owner's own opening or closing of the list, until the queue becomes
  // several messages or stops being several.
  const [chosen, setChosen] = useState(null)
  const several = items?.length > 1
  const [wasSeveral, setWasSeveral] = useState(several)
  if (several !== wasSeveral) {
    setWasSeveral(several)
    setChosen(null)
    // The one that stood alone sinks into the line; the new one never shows.
    if (several) setKeptCid(cidOf(items[0]))
  }
  const collapsed = chosen === null ? several : !chosen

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

  // A collapsed tray still shows the row open in the chat box: with no strip
  // above the box, that row and its Stop editing are the edit's only cue and
  // its only touch exit.
  const closed = collapsed && !single
  const onlyEdited = closed && items.some(msg => cidOf(msg) === inComposerCid)
  // Still the only one listed while it sinks away after the edit.
  const kept = onlyEdited ? inComposerCid : closed ? keptCid : null
  if (kept !== keptCid) setKeptCid(kept)

  // The row's `cid` is minted once at compose time and never changes across
  // the optimistic→confirm ts update, so an opened row stays open.
  const rows = items.map((msg, index) => (kept && cidOf(msg) !== kept ? null : <QueuedRow
    key={cidOf(msg)} msg={msg} chatId={chatId} number={index + 1} single={single} hint={hint}
    inComposer={inComposerCid === cidOf(msg)} inComposerSaving={inComposerSaving} onStopEditing={onStopEditing}
    steerActive={steerActive} steerBusy={steerBusy} onSteerOne={onSteerOne}
    onRetry={onRetry} onEditInComposer={onEditInComposer} onCancel={onCancel} viewer={viewer}
  />))

  return (
    <div
      className={`queued${single ? ' queued--single' : ''}`}
      role="list"
      aria-label="Queued messages"
    >
      <FootRise reserved open={!closed || onlyEdited}>
        {/* Two layers: the scroller is reversed, which keeps its lower end put. */}
        <div className="queued__items"><div className="queued__rows">{rows}</div></div>
      </FootRise>
      {!single && <div className="queued__bar">
        <button
          type="button"
          className="queued__hdr"
          // Keep composer focus (and the soft keyboard) put.
          onPointerDown={event => event.preventDefault()}
          onClick={() => setChosen(collapsed)}
          aria-expanded={!collapsed}
        >
          <ListEnd className="queued__icon" width={14} height={14} aria-hidden="true" />
          <span className="queued__count">
            {items.length} queued
          </span>
          {onlyEdited && (
            <span className="chat__sr-only">, showing only the message in the chat box</span>
          )}
          <span className="queued__hint">
            {hint}
          </span>
        </button>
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
    </div>
  )
}
