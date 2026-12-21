import './Notice.css'
import { CheckCircle, ExclamationMarkCircle, InfoCircle, Warning } from '@openai/apps-sdk-ui/components/Icon'

/**
 * Notice: the shell's one status card (see Notice.css for the look).
 *
 * Four tones, one shape: an icon in the tone's colour, a title in the tone's
 * text colour, the message in plain text, a whole thin outline and a light
 * wash of the tone. Never a coloured side stripe.
 *
 *   error    something failed               --danger
 *   warning  needs attention, nothing lost  --warning-fill (text: --warning-text)
 *   success  done, restored                 --green
 *   info     waiting, queued, paused        --accent
 *
 * `icon` replaces the tone's glyph (a chat card passes its LifecycleIcon).
 * With a `title` (and optional `aside` at the end of its row, such as a copy
 * button) the notice wraps title and `children` in one body, which carries
 * `role` ('alert' for a failure the reader must hear now). Without a title,
 * `children` go straight into the card's second column: a caller that keeps
 * its own announced region and actions beside it (the chat error card) lays
 * them out itself.
 */
const GLYPHS = { error: Warning, warning: ExclamationMarkCircle, success: CheckCircle, info: InfoCircle }
export const NOTICE_TONES = Object.keys(GLYPHS)

export default function Notice({
  tone = 'info',
  icon,
  title,
  aside,
  role,
  className,
  noticeRef,
  children,
}) {
  const known = GLYPHS[tone] ? tone : 'info'
  const Glyph = GLYPHS[known]
  return (
    <div
      ref={noticeRef}
      className={`m-notice${className ? ` ${className}` : ''}`}
      data-tone={known}
    >
      {icon ?? (
        <span className="m-notice__icon" aria-hidden="true">
          <Glyph width={18} height={18} />
        </span>
      )}
      {title || aside ? (
        <div className="m-notice__body" role={role}>
          <div className="m-notice__head">
            {title && <span className="m-notice__title">{title}</span>}
            {aside}
          </div>
          {children}
        </div>
      ) : children}
    </div>
  )
}
