/* A shell command to run on another computer, with its Copy button. A tap on
   the command selects it, so it can be copied by hand where the clipboard is
   refused. */
import { useEffect, useRef, useState } from 'react'
import { Check, Copy } from '@openai/apps-sdk-ui/components/Icon'

function selectContents(event) {
  const range = document.createRange()
  range.selectNodeContents(event.currentTarget)
  window.getSelection().removeAllRanges()
  window.getSelection().addRange(range)
}

export default function CopyCommand({ command, label = 'Command' }) {
  const [state, setState] = useState('idle')
  const reset = useRef(null)
  useEffect(() => () => clearTimeout(reset.current), [])
  const copy = async () => {
    clearTimeout(reset.current)
    const copied = await navigator.clipboard?.writeText(command).then(() => true, () => false)
    setState(copied ? 'copied' : 'failed')
    if (copied) reset.current = setTimeout(() => setState('idle'), 2000)
  }
  return (
    <div className="devices-command">
      <div className="devices-command__row">
        <code className="devices-command__text" aria-label={label} onClick={selectContents}>{command}</code>
        <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={copy}>
          {state === 'copied' ? <><Check width={15} height={15} aria-hidden="true" />Copied</> : <><Copy width={15} height={15} aria-hidden="true" />Copy</>}
        </button>
      </div>
      {state === 'failed' && <p className="settings-field__hint" role="status">Copy didn’t work here. Tap the command to select it, then copy it.</p>}
    </div>
  )
}
