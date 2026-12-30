/* Why an action on Settings › Devices or Shared Möbius failed, beside the
   control the owner tapped, in the text style of where it sits: a row's own
   text, an expanded device's details, a form, or the page. It scrolls just far
   enough to be seen, since a control may sit at the edge of the screen. */
import { useEffect, useRef } from 'react'

const STYLES = {
  row: 'settings-item__sub settings-item__sub--wrap devices-block__text--error',
  details: 'devices-block__text devices-block__text--error',
  form: 'settings-field__hint settings-field__hint--error',
  page: 'settings-message settings-message--error',
}

export default function ActionFailure({ place, message, className = '' }) {
  const line = useRef(null)
  useEffect(() => { line.current?.scrollIntoView({ block: 'nearest' }) }, [message])
  if (!message) return null
  const Line = place === 'row' ? 'span' : 'p'
  return <Line ref={line} className={`${STYLES[place]} devices-failure ${className}`.trim()} role="alert">{message}</Line>
}
