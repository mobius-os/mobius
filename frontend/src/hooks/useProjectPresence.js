import { useEffect } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client.js'
import { projectCollaborationKey } from '../lib/projectMembership.js'

const BEAT_MS = 25_000

// While `here`, everyone in the project sees this person online
// (routes/projects `heartbeat_project_presence`), and who else is here is read
// again with each beat.
export default function useProjectPresence(projectId, here = true) {
  const queryClient = useQueryClient()
  useEffect(() => {
    if (!here) return undefined
    let active = true
    const beat = async () => {
      try {
        await api.projects.heartbeat(projectId)
        if (active) void queryClient.invalidateQueries({ queryKey: projectCollaborationKey(projectId) })
      } catch { /* the next real request owns auth and error feedback */ }
    }
    void beat()
    const timer = window.setInterval(beat, BEAT_MS)
    return () => { active = false; window.clearInterval(timer) }
  }, [projectId, here, queryClient])
}
