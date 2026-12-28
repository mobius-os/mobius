/* A saved key card whose code (the vault's words, fields and answer hooks) downloads the first time a chat shows one. */
import { lazy, Suspense } from 'react'
import { LoadFailureBoundary } from '../ErrorBoundary/LazySurface.jsx'

const KeyQuestionCard = lazy(() => import('./KeyQuestionCard.jsx'))

/**
 * Until the code arrives the card's place holds a line that says so: never
 * the ordinary question, whose choices could be answered without the vault
 * and without the key answer guard. A failed download leaves a notice in the
 * card's place, offering Reload, and the rest of the transcript as it was.
 * The chat's scroll controller (useScrollMode.js) keeps a following reader at
 * the end, and a reader scrolled up where they were, when the card replaces
 * the line, as for any row that changes height.
 */
export default function LazyKeyQuestionCard(props) {
  return (
    <LoadFailureBoundary label="key-question-card" notice={<KeyCardLoadFailed />}>
      <Suspense fallback={<KeyCardLoading pendingCardRef={props.pendingCardRef} />}>
        <KeyQuestionCard {...props} />
      </Suspense>
    </LoadFailureBoundary>
  )
}

// It takes the open card's place for "Möbius asked you something" too.
function KeyCardLoading({ pendingCardRef }) {
  return (
    <div className="qcard" ref={pendingCardRef}>
      <p className="qcard__key-line" role="status" aria-busy="true">Loading the key request…</p>
    </div>
  )
}

function KeyCardLoadFailed() {
  return (
    <div className="qcard" role="alert">
      <p className="qcard__key-line">
        Couldn’t show this key request.
        <button type="button" className="lazy-panel-status__action" onClick={() => window.location.reload()}>
          Reload
        </button>
      </p>
    </div>
  )
}
