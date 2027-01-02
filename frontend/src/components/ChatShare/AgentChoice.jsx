/* Who a message in a shared chat is for: the chat's agent, the owner's own, or
   every agent there together. It sits right above the message box. `options`
   lists `[key, label]`; `children` follows on the right. */
import './AgentChoice.css'

export const THEIRS = 'theirs'
export const OWN = 'own'
export const TOGETHER = 'together'

export default function AgentChoice({ options, picked, onPick, busy = false, children }) {
  return (
    <div className="agent-choice">
      <div className="agent-choice__options" role="radiogroup" aria-label="Who to ask">
        {options.map(([key, label], index) => [
          index > 0 && <span key={`${key}-separator`} className="agent-choice__separator" aria-hidden="true">/</span>,
          <button
            key={key}
            type="button"
            role="radio"
            className="agent-choice__option"
            aria-checked={picked === key}
            disabled={busy}
            onClick={picked === key ? undefined : () => onPick(key)}
          >{label}</button>,
        ])}
      </div>
      {children}
    </div>
  )
}

/** The choices in a chat `sharer` shared with the owner. */
export const receivedOptions = (sharer, together) => [
  [THEIRS, sharer ? `${sharer}’s agent` : 'Their agent'], [OWN, 'Your agent'], ...(together ? [[TOGETHER, 'Together']] : []),
]
