import ResumeButton from './ResumeButton.jsx'

// The actions of a paused turn's card, laid out like every card's foot:
// "Switch provider", then the retry, which ends the row as the main action.
// Each appears only when it applies, so a card with just a retry (a restart, a
// storage wait) renders that alone.
export default function RecoveryActions({
  resume,
  onSwitchProvider,
  resumeState,
  submissionBlocked,
}) {
  if (!resume && !onSwitchProvider) return null
  return (
    <div className="chat__recovery-actionbar">
      {onSwitchProvider && (
        <button
          type="button"
          className="chat__recovery-action chat__recovery-action--outline"
          onClick={onSwitchProvider}
          disabled={submissionBlocked}
        >
          Switch provider
        </button>
      )}
      {resume && (
        <ResumeButton
          label={resume.label}
          pendingLabel={resume.pendingLabel}
          onClick={resume.onClick}
          resumeState={resumeState}
          submissionBlocked={submissionBlocked}
        />
      )}
    </div>
  )
}
