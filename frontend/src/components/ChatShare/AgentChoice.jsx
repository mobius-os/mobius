/* Who a message in a chat shared with the owner is for: that chat's agent or
   her own. It sits right above the message box, in the frame that shows the
   chat and in her own agent's composer that takes that one's place
   (OwnAgent.jsx). `theirs` is the @handle of the person who shared the chat;
   `children` follows on the right. */
import './AgentChoice.css'

export default function AgentChoice({ theirs = '', own, onPick, busy = false, children }) {
  const option = (label, isOwn) => (
    <button
      type="button"
      role="radio"
      className="agent-choice__option"
      aria-checked={own === isOwn}
      disabled={busy}
      onClick={own === isOwn ? undefined : () => onPick(isOwn)}
    >{label}</button>
  )
  return (
    <div className="agent-choice">
      <div className="agent-choice__options" role="radiogroup" aria-label="Who to ask">
        {option(theirs ? `${theirs}’s agent` : 'Their agent', false)}
        <span className="agent-choice__separator" aria-hidden="true">/</span>
        {option('Your agent', true)}
      </div>
      {children}
    </div>
  )
}
