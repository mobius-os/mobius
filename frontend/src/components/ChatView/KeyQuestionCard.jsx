/* A saved key card: the ordinary QuestionCard plus the live vault request (useKeyRequestCard.js), or a locked key's Unlock card (useKeyUnlockCard.js). */
import QuestionCard from './QuestionCard.jsx'
import KeyRequestDetails from './KeyRequestDetails.jsx'
import { KeyUnlockDetails, KeyUnlockField } from './KeyUnlockDetails.jsx'
import { KeyPasteField } from '../SettingsView/KeyRequest.jsx'
import useKeyRequestCard from './useKeyRequestCard.js'
import useKeyUnlockCard from './useKeyUnlockCard.js'

/**
 * What QuestionCard draws for a key card: the request's own lines and, once
 * Allow (or Unlock) is chosen, the field its value goes in. QuestionCard
 * imports none of the vault's UI, so that code downloads with this card
 * (MsgContent.jsx loads it on demand) rather than with every chat.
 */
function withKeyParts(card) {
  return card.unlock
    ? {
        ...card,
        details: <KeyUnlockDetails card={card} />,
        valueField: disabled => <KeyUnlockField card={card} disabled={disabled} />,
      }
    : {
        ...card,
        details: <KeyRequestDetails card={card} />,
        valueField: disabled => <KeyPasteField answer={card.answer} disabled={disabled} />,
      }
}

/**
 * The wrapper carries the key answer guard (useKeyAnswerGuard.js): it hears
 * every press and key on the card and tracks where the card sits, so Submit
 * wakes only once the card has been seen, still and untouched for a moment.
 * Both hooks always run (hooks keep their order); each answers only its own
 * kind of card and returns null for the other.
 */
export default function KeyQuestionCard({ keyRequest, ...props }) {
  const live = !props.answeredMap && !props.disabled
  const unlock = Boolean(keyRequest?.unlock)
  const requestCard = useKeyRequestCard(unlock ? null : keyRequest, { live })
  const unlockCard = useKeyUnlockCard(unlock ? keyRequest : null, { live })
  const keyCard = withKeyParts(unlockCard || requestCard)
  return (
    <div {...keyCard.guard.cardProps}>
      <QuestionCard {...props} keyCard={keyCard} />
    </div>
  )
}
