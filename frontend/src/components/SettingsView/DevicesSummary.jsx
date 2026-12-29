/* The owner's row for Devices on the Settings overview, and the one for Shared
   Möbius inside Devices: a count, and a badge only for what needs them. Each
   opens its own page, so neither carries an arrow. A shared-browser guest
   never sees them (SettingsView: showOwnerAccounts). */
import { Desktop, Users } from '@openai/apps-sdk-ui/components/Icon'
import { devicesSummary, offersNeedingYou, sharedSummary, unreadInvitations } from '../../lib/devices.js'
import { useDeviceList } from './deviceLists.js'

const ICON = { width: 18, height: 18 }

function NeedsYou({ count }) {
  return count > 0 ? <span className="settings-badge settings-badge--accent">{count} need{count === 1 ? 's' : ''} you</span> : null
}

function SummaryRow({ icon, title, summary, needsYou, onOpen }) {
  return (
    <button type="button" className="settings-item" onClick={onOpen} aria-label={`${title}: ${summary}${needsYou ? `, ${needsYou} need${needsYou === 1 ? 's' : ''} you` : ''}`}>
      <span className="settings-item__icon" aria-hidden="true">{icon}</span>
      <span className="settings-item__body">
        <span className="settings-item__title">{title}</span>
        <span className="settings-item__sub settings-item__sub--wrap">{summary}</span>
      </span>
      <NeedsYou count={needsYou} />
    </button>
  )
}

const lineOf = (list, describe) => list.data ? describe() : list.status === 'failed' ? 'Could not check right now' : 'Checking…'

export function DevicesSummary({ onOpen }) {
  const hosts = useDeviceList('hosts')
  const offers = useDeviceList('offers')
  // Shared Möbius sits inside Devices, so its invitations count here too.
  const shared = useDeviceList('shared')
  return <SummaryRow icon={<Desktop {...ICON} />} title="Devices" onOpen={onOpen}
    summary={lineOf(hosts, () => devicesSummary(hosts.items))} needsYou={offersNeedingYou(offers.data) + unreadInvitations(shared.items)} />
}

export function SharedMobiusSummary({ onOpen }) {
  const grants = useDeviceList('grants')
  const shared = useDeviceList('shared')
  // Shared with me needs a linked mobius.you account; without one the row
  // still counts the people who have access here.
  return <SummaryRow icon={<Users {...ICON} />} title="Shared Möbius" onOpen={onOpen}
    summary={lineOf(grants, () => sharedSummary(grants.items, shared.items))} needsYou={unreadInvitations(shared.items)} />
}

/** The Devices page's status line, under its title. */
export function DevicesStatus() {
  const hosts = useDeviceList('hosts')
  if (!hosts.data) return null
  const online = hosts.items.filter(host => host.online).length
  return <span>{hosts.items.length ? `${online} of ${hosts.items.length} online` : 'No devices paired'}</span>
}
