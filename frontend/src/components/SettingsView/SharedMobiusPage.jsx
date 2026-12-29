/* Settings › Accounts › Shared Möbius: who may use this Möbius from their own
   browser, and the Möbius others shared with this owner. People with access
   poll while the page is open and Settings is showing; Shared with me reads
   through to mobius.you, so it refreshes once a minute. */
import { STALE_NOTE, useDeviceList } from './deviceLists.js'
import useKeyedActions from './useKeyedActions.js'
import usePaneConfirm from './usePaneConfirm.jsx'
import PeopleWithAccess from './PeopleWithAccess.jsx'
import SharedWithMe from './SharedWithMe.jsx'
import './Devices.css'

const SHARED_MS = 60_000

export default function SharedMobiusPage({ active = true, onLinkAccount }) {
  const action = useKeyedActions()
  const [confirm, dialog] = usePaneConfirm()
  const grants = useDeviceList('grants', { poll: active })
  const shared = useDeviceList('shared', { poll: active, interval: SHARED_MS })
  return (
    <>
      {action.error && <p className="settings-message settings-message--error" role="alert">{action.error}</p>}
      {(grants.status === 'stale' || shared.status === 'stale') && <p className="settings-message" role="status">{STALE_NOTE}</p>}
      <PeopleWithAccess grants={grants} action={action} confirm={confirm} />
      <SharedWithMe shared={shared} action={action} onLinkAccount={onLinkAccount} />
      <p className="settings-group__foot">Sharing needs this Möbius at a public HTTPS address. It isn’t screen sharing or a separate account: people with access act in your workspace, and revoking can’t undo what they already copied or changed.</p>
      {dialog}
    </>
  )
}
