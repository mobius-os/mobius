import { ArrowLeft } from '@openai/apps-sdk-ui/components/Icon'

// The header of a page inside Settings: Back, then its mark, name and one
// line about it. `actions` sits at the end of the line (a page that is one
// document keeps its Save there).
export default function SettingsSubhead({ title, mark, round = false, subtitle, onBack, backLabel = 'Back to Settings', actions = null }) {
  return (
    <header className="settings-subhead">
      <button type="button" className="settings-subhead__back" aria-label={backLabel} onClick={onBack}>
        <ArrowLeft width={18} height={18} aria-hidden="true" />
      </button>
      {mark && <span className={`settings-subhead__mark${round ? ' settings-subhead__mark--round' : ''}`} aria-hidden="true">{mark}</span>}
      <div className="settings-subhead__copy">
        <h1 className="settings-subhead__title">{title}</h1>
        {subtitle && <div className="settings-subhead__sub">{subtitle}</div>}
      </div>
      {actions}
    </header>
  )
}
