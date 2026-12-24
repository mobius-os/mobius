/** Customization's "Let the agent change Möbius itself" switch row: the
 * SidebarSettings switch pattern, with a confirmation before turning on. */
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import Wrench from 'lucide-react/dist/esm/icons/wrench.mjs'
import { EDIT_MODE_TITLE, editModeLine } from '../../lib/agentEditMode.js'
import useAgentEditMode from './useAgentEditMode.js'

export default function AgentEditModeRow({ active = true }) {
  const { allowed, loadError, saving, error, change } = useAgentEditMode({ active })
  return (
    <>
      <label className="settings-item settings-item--icon-row settings-item--toggle" htmlFor="settings-agent-edit-mode">
        <span className="settings-item__icon" aria-hidden="true"><Wrench width={18} height={18} /></span>
        <span className="settings-item__body">
          <span className="settings-item__title" id="settings-agent-edit-mode-title">{EDIT_MODE_TITLE}</span>
          <span className="settings-item__sub settings-item__sub--wrap">{editModeLine(allowed, { loadError })}</span>
        </span>
        <span className="settings-item__trail">
          <Switch className="settings-switch" id="settings-agent-edit-mode" aria-labelledby="settings-agent-edit-mode-title"
            checked={allowed === true} disabled={typeof allowed !== 'boolean' || saving} onCheckedChange={change} />
        </span>
      </label>
      {error && <div className="settings-item-panel"><p className="settings-message settings-message--error" role="alert">{error}</p></div>}
    </>
  )
}
