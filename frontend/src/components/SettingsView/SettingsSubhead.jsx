import { ChevronLeft } from '@openai/apps-sdk-ui/components/Icon'

/** A sub-page's top: a link back, named after the page it opens, then this
 *  page's own title, its logo and a status line. `actions` sits at the end of
 *  the link's line, which stays in view (a page that is one document keeps its
 *  Save there). */
export default function SettingsSubhead({ title, logo, status, onBack, parent = 'Settings', actions = null }) {
  return (
    <>
      <div className="settings-back">
        <button type="button" className="settings-back__link" aria-label={`Back to ${parent}`} onClick={onBack}>
          <ChevronLeft width={20} height={20} aria-hidden="true" />{parent}
        </button>
        {actions}
      </div>
      <header className="settings-subhead">
        <h1 className="settings-subhead__title">
          {logo && <span className="settings-subhead__logo" aria-hidden="true">{logo}</span>}
          {title}
        </h1>
        {status && <div className="settings-subhead__status">{status}</div>}
      </header>
    </>
  )
}
