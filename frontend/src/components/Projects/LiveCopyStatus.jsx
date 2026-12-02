/* The status-bar entry of a live copy: a project shared with this Möbius by
   @handle, kept in step with the shared one in both directions. Clicking it
   syncs now. */
import { useQuery } from '@tanstack/react-query'
import Cloud from 'lucide-react/dist/esm/icons/cloud.mjs'
import CloudOff from 'lucide-react/dist/esm/icons/cloud-off.mjs'
import CirclePause from 'lucide-react/dist/esm/icons/circle-pause.mjs'
import RefreshCw from 'lucide-react/dist/esm/icons/refresh-cw.mjs'
import { api, jsonOrThrow } from '../../api/client.js'

export function liveCopyQueryKey(projectId) {
  return ['projects', 'live-copy', String(projectId)]
}

function syncedAgo(value) {
  const time = value ? Date.parse(value) : NaN
  if (!Number.isFinite(time)) return ''
  const seconds = Math.max(0, Math.round((Date.now() - time) / 1000))
  if (seconds < 60) return 'just now'
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`
  return new Date(time).toLocaleString()
}

export function liveCopyLabel(status, handle) {
  const who = `@${status?.from_handle || handle || 'owner'}`
  switch (status?.state) {
    case 'connected': return { text: `Synced with ${who}`, Icon: Cloud }
    case 'offline': return { text: `Offline · ${who}`, Icon: CloudOff }
    case 'paused': return { text: 'Sync paused', Icon: CirclePause }
    case 'ended': return { text: `Access ended · ${who}`, Icon: CloudOff }
    default: return { text: `Syncing with ${who}…`, Icon: RefreshCw }
  }
}

export default function LiveCopyStatus({ projectId, handle, className }) {
  const query = useQuery({
    queryKey: liveCopyQueryKey(projectId),
    queryFn: async () => jsonOrThrow(await api.projects.liveCopy(projectId), 'Sync status failed:'),
    refetchInterval: 10_000,
  })
  const status = query.data
  const { text, Icon } = liveCopyLabel(status, handle)
  const ago = syncedAgo(status?.last_synced_at)
  const title = [
    status?.detail,
    ago && `Last synced ${ago}`,
    status?.state === 'ended' ? '' : 'Changes apply in both projects as they happen. Click to sync now.',
  ].filter(Boolean).join(' · ')
  async function syncNow() {
    try {
      await api.projects.syncLiveCopy(projectId)
    } finally {
      window.setTimeout(() => void query.refetch(), 1500)
    }
  }
  return (
    <button type="button" className={className} onClick={() => void syncNow()} title={title} aria-label={`${text}. ${title}`}>
      <Icon size={13} aria-hidden="true" />
      <span>{text}</span>
    </button>
  )
}
