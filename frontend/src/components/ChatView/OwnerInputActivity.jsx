/* An owner_input tool row: a tool-call row whose detail shows what the agent asked the owner. */

import { useId, useRef } from 'react'
import { InlineMarkdown, StandardMarkdown } from './markdown/BlockRenderer.jsx'
import { ActivityTypeIcon } from './ActivityLineHeader.jsx'
import { useDisclosureState } from './disclosureState.js'
import { preserveTogglePosition } from './preserveTogglePosition.js'
import { effectiveToolName, toolActivityIcon, toolCallLabel } from './toolActivityLabel.js'

const KIND_LABELS = { approval: 'Approval', restart: 'Restart Möbius', secret: 'Secure input' }

/**
 * Rendered by ToolBlock for an `owner_input` call, in the generic tool row's
 * own classes. `asked` is ownerInputAsked(t). Its detail is read-only: the
 * request itself is answered on the owner-requests panel.
 */
export default function OwnerInputActivity({ t, asked, chatId, compact = false, disclosureKey, onInternalNav }) {
  const [open, setOpen] = useDisclosureState(chatId, disclosureKey)
  const headerRef = useRef(null)
  const detailRef = useRef(null)
  const headerId = useId()
  const detailId = useId()
  const label = toolCallLabel(t)
  const iconKind = toolActivityIcon(effectiveToolName(t))
  const facts = [asked.op, asked.key, asked.kind && (KIND_LABELS[asked.kind] || asked.kind)].filter(Boolean).join(' · ')
  return (
    <div className={`chat__tool chat__tool--${t.status === 'running' ? 'running' : 'done'}${compact ? ' chat__tool--compact' : ''}`}>
      <button
        ref={headerRef}
        id={headerId}
        type="button"
        className="chat__tool-header"
        aria-expanded={open}
        aria-controls={detailId}
        onClick={() => {
          preserveTogglePosition(headerRef.current, detailRef.current)
          setOpen(o => !o)
        }}
      >
        <span className="chat__tool-icon" data-tool-kind={iconKind} aria-hidden="true">
          <ActivityTypeIcon kind={iconKind} />
        </span>
        <span className="chat__tool-name" title={label}>{label}</span>
      </button>
      <div
        ref={detailRef}
        id={detailId}
        className="chat__tool-detail chat__asked-detail"
        data-chat-scroll-region
        tabIndex={open ? 0 : undefined}
        role="region"
        aria-labelledby={headerId}
        hidden={!open}
      >
        {open && (
          <div className="chat__tool-section">
            {facts && <span className="chat__tool-section-label">{facts}</span>}
            {asked.prompt && (
              <div className="chat__asked-prompt">
                <StandardMarkdown text={asked.prompt} literalTags onInternalNav={onInternalNav} />
              </div>
            )}
            {asked.context && <div className="chat__asked-context">{asked.context}</div>}
            {asked.options.length > 0 && (
              <ul className="chat__asked-options">
                {asked.options.map((option, i) => (
                  <li key={i}>
                    <InlineMarkdown text={option.label} />
                    {option.description && <span className="chat__asked-option-desc"> · <InlineMarkdown text={option.description} /></span>}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>
    </div>
  )
}
