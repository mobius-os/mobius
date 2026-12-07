/* A saved key card: the ordinary QuestionCard plus the live vault request (useKeyRequestCard.js), or a locked key's Unlock card (useKeyUnlockCard.js). */
import QuestionCard from './QuestionCard.jsx'
import useKeyRequestCard from './useKeyRequestCard.js'
import useKeyUnlockCard from './useKeyUnlockCard.js'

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
  const keyCard = unlockCard || requestCard
  return (
    <div {...keyCard.guard.cardProps}>
      <QuestionCard {...props} keyCard={keyCard} />
    </div>
  )
}
