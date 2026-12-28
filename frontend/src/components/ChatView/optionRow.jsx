/* One choice of an owner card: its row, the control that holds its label, and its explanation. */

import { Check } from '@openai/apps-sdk-ui/components/Icon'
import { InlineMarkdown, StandardMarkdown } from './markdown/BlockRenderer.jsx'
import { INTERACTIVE_TARGET } from '../../lib/interactiveTarget.js'
import {
  pointerSelectionChangedWithin,
  textSelectionSnapshot,
} from '../../lib/selectableTextControl.js'


// The label of an owner card whose choice is an authority, not an answer: an
// approval request (OwnerRequestsPanel), and a connected service's owner-only
// card (QuestionCard). Kept here, with the row both already import, so neither
// card pulls the other's module into its chunk.
export const APPROVAL_LABEL = 'Approval'

/**
 * The numbered mark of an owner-requests row, in its question's shape, as
 * radio buttons and checkboxes are told apart: a round chip for one choice
 * (`role` radio), a square one for several (checkbox), which shows a tick in
 * place of its number once chosen. Decoration: the control's role says which.
 */
export function numberMark({ number, role = 'radio', active = false }) {
  const several = role === 'checkbox'
  return (
    <span className={`qcard__mark qcard__mark--num qcard__mark--num-${several ? 'box' : 'round'}`} aria-hidden="true">
      {several && active ? <Check className="qcard__mark-tick" width={14} height={14} /> : number}
    </span>
  )
}

/**
 * The row of one option, shared by questions, approvals and a restart entry.
 * A plain render function rather than a component, so the card's own tree
 * holds the control. `selectionRef` is the card's ref for the text selection
 * a pointer began with: a tap that ends a text selection never picks.
 * `number`, when given, replaces the radio or checkbox glyph with a numbered
 * mark in the same shape (numberMark; the owner-requests list), and `tag` is
 * a quiet note after the label. `title`, when given, is the label as reading
 * content that may hold links of its own: it stands beside the control, which
 * is then the mark alone, named by it.
 * `rowClass` names the row and its `--on`, `--dim` and `--static` states:
 * `qcard__opt`, a card's chip, unless a list styles its rows as its own
 * (the owner-requests block's `owner-requests__opt`).
 */
export function optionRow({
  rowKey, label, description, descriptionId, role = 'radio', active = false,
  dimmed = false, inactive = false, selectionRef, onPick, onInternalNav,
  number, tag, title, titleId, rowClass = 'qcard__opt',
}) {
  const shownTag = tag && <>{' '}<span className="qcard__opt-tag">{tag}</span></>
  const pick = (event) => {
    const selectionBeforePointer = selectionRef.current
    selectionRef.current = null
    if (
      event.detail !== 0
      && pointerSelectionChangedWithin(selectionBeforePointer, event.currentTarget)
    ) return
    onPick()
  }
  return (
    <div
      key={rowKey}
      className={`${rowClass}${active ? ` ${rowClass}--on` : ''}${dimmed ? ` ${rowClass}--dim` : ''}${inactive ? ` ${rowClass}--static` : ''}`}
      onPointerDown={inactive ? undefined : () => {
        selectionRef.current = textSelectionSnapshot()
      }}
      // A tap on the explanation text picks the choice too. Its links, image
      // previews (including the portaled lightbox) and copy buttons, and the
      // choice itself, keep their own clicks.
      onClick={inactive ? undefined : (event) => {
        if (!event.currentTarget.contains(event.target)) return
        if (event.target.closest(INTERACTIVE_TARGET)) return
        pick(event)
      }}
    >
      {/* The control holds only the formatted label, so it never nests links
          or buttons. The explanation stays visible on touch as its own
          content, described to assistive technology through
          aria-describedby. */}
      <div
        className="qcard__opt-choice"
        tabIndex={inactive ? undefined : 0}
        role={role}
        aria-checked={active}
        aria-disabled={inactive || undefined}
        aria-labelledby={title ? titleId : undefined}
        aria-describedby={description ? descriptionId : undefined}
        onClick={inactive ? undefined : pick}
        onKeyDown={inactive ? undefined : (event) => {
          if (event.repeat || (event.key !== 'Enter' && event.key !== ' ')) return
          event.preventDefault()
          onPick()
        }}
      >
        {number == null
          ? (
            <span
              className={`qcard__mark qcard__mark--${role === 'checkbox' ? 'box' : 'radio'}`}
              aria-hidden="true"
            />
          )
          : numberMark({ number, role, active })}
        {!title && <span className="qcard__opt-label"><InlineMarkdown text={label} />{shownTag}</span>}
      </div>
      {title && <div className="qcard__opt-label" id={titleId}>{title}{shownTag}</div>}
      {description && (
        <div className="qcard__opt-desc" id={descriptionId}>
          <StandardMarkdown text={description} literalTags onInternalNav={onInternalNav} />
        </div>
      )}
    </div>
  )
}
