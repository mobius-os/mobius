/* The one way back in Projects: a quiet link named after where it goes, like
   the one at the top of a Settings page. */
import { ChevronLeft } from '@openai/apps-sdk-ui/components/Icon'
import './BackLink.css'

export function BackLink({ to, named = true, className = '', ...rest }) {
  return (
    <button type="button" className={`back-link ${className}`.trim()} aria-label={`Back to ${to}`} {...rest}>
      <ChevronLeft width={20} height={20} aria-hidden="true" />{named && <span>{to}</span>}
    </button>
  )
}

// A header's start: the link back above the title it leaves, in one row's
// height, with the chevron beside both. Without `onBack` it is the title alone,
// and without a title (the page has its own) the link alone. With `named` off
// the chevron stands beside the title by itself.
export function BackTitle({ to, named, onBack, children }) {
  return (
    <div className="back-title">
      {onBack && <BackLink to={to} named={named} onClick={onBack} />}
      {children}
    </div>
  )
}
