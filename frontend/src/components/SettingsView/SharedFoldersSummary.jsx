/* The Shared folders row in Settings › Agents and apps: a count and what needs you; the row opens the page. */
import { Folder } from '@openai/apps-sdk-ui/components/Icon'
import { isSharedBrowserAuth } from '../../api/client.js'
import useSavedRow from '../../hooks/useSavedRow.js'
import useSharedFolders from '../../hooks/useSharedFolders.js'
import useOtherDeviceFolders from './useOtherDeviceFolders.js'
import { folderCount, needsYouCount } from './sharedFolderLabels.js'
import './SharedFoldersSection.css'

function summaryOf({ here, elsewhere, devices }) {
  if (elsewhere === null) {
    return `${here ? folderCount(here) : 'No folders'} on this browser. Other browsers couldn’t be checked.`
  }
  if (here + elsewhere === 0) return 'Let agents use files on your devices'
  const browsers = devices + (here ? 1 : 0)
  return `${folderCount(here + elsewhere)} on ${browsers} browser${browsers === 1 ? '' : 's'}`
}

export default function SharedFoldersSummary({ onOpen }) {
  if (isSharedBrowserAuth()) return null
  return <Summary onOpen={onOpen} />
}

function Summary({ onOpen }) {
  const state = useSharedFolders()
  const { devices, loaded, answered } = useOtherDeviceFolders(state.folders)
  // The counts come from this browser and from the server; until both have
  // settled the row keeps what it last said, or says nothing, so the text
  // never recounts from a half answer. A failed server read keeps the saved
  // figures for the other browsers, or says they could not be checked.
  const off = state.status === 'restart'
  const live = state.status === 'loading' || !loaded || off ? null : {
    here: state.folders.length,
    elsewhere: devices.reduce((total, device) => total + device.folders.length, 0),
    devices: devices.length,
    needsYou: needsYouCount(state.folders),
  }
  const saved = useSavedRow('shared-folders', answered ? live : null)
  const row = live && !answered
    ? { ...live, elsewhere: saved?.elsewhere ?? null, devices: saved?.devices }
    : live || saved
  const summary = off ? 'Off. Restart Möbius to turn them on.' : row ? summaryOf(row) : 'Checking…'
  const needsYou = off ? needsYouCount(state.folders) : row?.needsYou ?? 0
  return (
    // Opens its own page, so no arrow: arrows in Settings mean "expands here".
    <button type="button" className="settings-item" onClick={onOpen} aria-label={`Shared folders: ${summary}`}>
      <span className="settings-item__icon" aria-hidden="true"><Folder width={18} height={18} /></span>
      <span className="settings-item__body">
        <span className="settings-item__title">Shared folders</span>
        <span className="settings-item__sub settings-item__sub--wrap">{summary}</span>
      </span>
      {needsYou > 0 && <span className="settings-badge settings-badge--accent">{needsYou} need{needsYou === 1 ? 's' : ''} you</span>}
    </button>
  )
}
