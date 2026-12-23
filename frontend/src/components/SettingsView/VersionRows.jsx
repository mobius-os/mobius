/** The Version row in the Updates list: Latest or Stable as one two-way switch that saves on a press. */
import { useId, useState } from 'react'
import { Branch } from '@openai/apps-sdk-ui/components/Icon'
import {
  RELEASE_CHANNELS, STABLE_NOT_HOSTED, channelSavedNote, channelWaitNote, runningRelease,
} from '../../lib/platformVersion.js'
import useReleaseVersion from './useReleaseVersion.js'
import './VersionRows.css'

export function VersionRowsView({ view, active = true, loadError, error, saving, choose, staleNote, retryRead }) {
  const titleId = useId()
  const [pressed, setPressed] = useState(null)
  const [notice, setNotice] = useState('')
  // The pressed choice shows while it is being saved; a refusal falls back to
  // the saved channel, with the server's reason under the row.
  const channel = saving ? pressed : view?.channel
  const detail = view ? runningRelease(view) : loadError || 'Checking…'
  const waitNote = channelWaitNote(view)

  async function press(option, unavailable) {
    if (saving) return
    setNotice(unavailable ? STABLE_NOT_HOSTED : '')
    if (unavailable || option.id === view.channel) return
    setPressed(option.id)
    if (await choose(option.id)) setNotice(channelSavedNote(option.id))
  }

  return <>
    <div className="settings-item settings-item--icon-row">
      <span className="settings-item__icon" aria-hidden="true"><Branch width={18} height={18} /></span>
      <span className="settings-item__body">
        <span id={titleId} className="settings-item__title">Version</span>
        {detail && <span className="settings-item__sub settings-item__sub--wrap">{detail}</span>}
      </span>
      <span className="settings-item__trail">
        <span className="release-channel" role="group" aria-labelledby={titleId} aria-busy={saving || undefined}>
          {RELEASE_CHANNELS.map(option => {
            // Still pressable, so a press can say why (a phone has no hover).
            const unavailable = option.id === 'stable' && view?.stable_available === false && view.channel !== 'stable'
            return (
              <button key={option.id} type="button" className="release-channel__option" title={option.detail}
                aria-pressed={channel === option.id} aria-disabled={unavailable || undefined}
                disabled={!active || !view} onClick={() => press(option, unavailable)}>{option.name}</button>
            )
          })}
        </span>
      </span>
    </div>
    <div className="settings-item-panel platform-updates__notes">
      {error && <p className="platform-updates__description release-channel__error" role="alert">{error}</p>}
      {waitNote && <p className="platform-updates__description">{waitNote}</p>}
      {staleNote ? <div className="platform-updates__description" role="alert">
        <p>{staleNote}</p>
        <button type="button" className="settings__btn settings__btn--outline settings__btn--sm" onClick={retryRead}>Try again</button>
      </div> : notice && <p className="platform-updates__description" role="status">{notice}</p>}
    </div>
  </>
}

export default function VersionRows({ active, refreshKey, onChosen }) {
  return <VersionRowsView active={active} {...useReleaseVersion({ active, refreshKey, onChosen })} />
}
