import { useLayoutEffect, useState } from 'react'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import { routeRemoteProject } from '../../api/client.js'
import SharedProjectWorkspace from './SharedProjectWorkspace.jsx'

// A project that lives on another Möbius, opened inside this one. Nothing is
// copied here: while it is on screen, the API client sends its project calls
// through this Möbius to the owner's (routeRemoteProject). `invite` is the
// accepted invitation row (routes/project_handle_invites).
export default function RemoteProject({ invite, onClose }) {
  const projectId = invite.remote_project_id
  const [routed, setRouted] = useState(false)
  // Route before the workspace mounts, so its first request already goes to
  // the owner's Möbius.
  useLayoutEffect(() => {
    const release = routeRemoteProject(projectId, invite.id)
    setRouted(true)
    return () => { setRouted(false); release() }
  }, [projectId, invite.id])
  if (!routed) return null
  return (
    <SharedProjectWorkspace
      projectId={projectId}
      embedded
      chats={false}
      exit={{ label: 'Projects', icon: ArrowLeft, onClick: onClose }}
    />
  )
}
