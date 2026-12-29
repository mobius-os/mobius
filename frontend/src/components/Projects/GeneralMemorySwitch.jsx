/* Whether this project's agents may use what Möbius knows from outside it
   (backend general_memory): a row under the Memory page's title. Only the
   owner sees it. */
import { useState } from 'react'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import { jsonOrThrow } from '../../api/client.js'
import { projectKnowledge } from '../../api/projectKnowledge.js'
import '../ui/Switch.css'
import './GeneralMemorySwitch.css'

function explains({ enabled, locked }, shared) {
  if (shared) return 'Off while shared. Everyone here can see this project’s memory.'
  if (locked) return 'Off until you trust this project again, in People.'
  return enabled ? 'Agents also use what Möbius knows about you.' : 'Agents use only what’s in this project.'
}

export default function GeneralMemorySwitch({ project, value, onSaved }) {
  // The choice being saved, shown at once.
  const [saving, setSaving] = useState(null)
  const [error, setError] = useState('')
  const enabled = saving ?? value.enabled

  async function change(next) {
    setSaving(next); setError('')
    try {
      await onSaved(await jsonOrThrow(await projectKnowledge.setGeneralMemory(project.id, next), 'Could not save this'))
    } catch (cause) { setError(cause.message) } finally { setSaving(null) }
  }

  return <>
    <div className="settings-list general-memory">
      <label className="settings-item" htmlFor="project-general-memory">
        <span className="settings-item__body">
          <span className="settings-item__title" id="project-general-memory-title">General memory</span>
          <span className="settings-item__sub settings-item__sub--wrap" id="project-general-memory-about">{explains({ ...value, enabled }, project.shared)}</span>
        </span>
        <Switch className="settings-switch" id="project-general-memory" aria-labelledby="project-general-memory-title" aria-describedby="project-general-memory-about" checked={enabled && !value.locked} disabled={value.locked || saving != null} onCheckedChange={change} />
      </label>
    </div>
    {error && <span className="settings-message--error" role="alert">{error}</span>}
  </>
}
