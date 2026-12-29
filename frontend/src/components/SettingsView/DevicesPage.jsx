/* Settings › Devices: the owner's paired devices, offers to control another
   owner's Möbius, and who has access to this one. Its lists poll
   only while this page is open and Settings is showing (`active`). */
import { useCallback, useState } from 'react'
import { STALE_NOTE, useDeviceList } from './deviceLists.js'
import useAccessOffers from './useAccessOffers.js'
import useCommandTails from './useCommandTails.js'
import useKeyedActions from './useKeyedActions.js'
import usePaneConfirm from './usePaneConfirm.jsx'
import DevicesGroup from './DevicesGroup.jsx'
import OutboundAccess from './OutboundAccess.jsx'
import ReceivedOffers from './ReceivedOffers.jsx'
import './Devices.css'

// Follow pairing and working devices closely, so their results show promptly.
const FAST_MS = 1500
const SLOW_MS = 5000

const hostsInterval = data => (data?.hosts || []).some(host => host.busy || !host.paired) ? FAST_MS : SLOW_MS

export default function DevicesPage({ active = true, onOpenSharedMobius }) {
  const [notice, setNotice] = useState(null)
  // Any next action supersedes the last action's note.
  const clearNotice = useCallback(() => setNotice(null), [])
  const action = useKeyedActions({ onStart: clearNotice })
  const [confirm, dialog] = usePaneConfirm()
  const hosts = useDeviceList('hosts', { poll: active, interval: hostsInterval })
  const outbound = useDeviceList('outbound', { poll: active })
  const offers = useDeviceList('offers', { poll: active })
  const access = useAccessOffers({ outbound, offers, hosts, action, setNotice })
  const tails = useCommandTails(hosts.items, { follow: active && hosts.status === 'ready' })
  const stale = [hosts, outbound, offers].some(list => list.status === 'stale')
  return (
    <>
      {action.error && <p className="settings-message settings-message--error" role="alert">{action.error}</p>}
      {stale && <p className="settings-message" role="status">{STALE_NOTE}</p>}
      <ReceivedOffers offers={offers.data?.received || []} locked={offers.status !== 'ready' || access.settling}
        pending={action.pending} onAccept={access.accept} onDecline={access.decline} />
      <DevicesGroup hosts={hosts} tails={tails} action={action} confirm={confirm} />
      <OutboundAccess outbound={outbound} offers={offers} access={access} action={action} confirm={confirm} notice={notice} onOpenSharedMobius={onOpenSharedMobius} />
      {dialog}
    </>
  )
}
