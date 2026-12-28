import { useEffect, useRef } from 'react'
import { api, remoteProjectInvite } from '../../api/client.js'
import { appQueries, chatAppArtifactQueries, projectQueries } from '../../hooks/queries.js'
import { parseAppSourceProjectId } from '../../lib/appSourceProject.js'
import * as tabModel from './tabModel.js'

// The navigation is already authoritative locally, so the opened row moves in
// Recents at once while the durable cross-session marker catches up. Offline
// navigation stays useful and keeps the optimistic order for this session;
// the next live list fetch restores server truth.
function recordOpening({ queryClient, queryKey, promoteRow, save, onSaved, onRefused }) {
  const promote = () => {
    queryClient.setQueryData(queryKey, rows => (
      Array.isArray(rows) ? rows.map(promoteRow) : rows
    ))
  }
  promote()
  void save()
    .then(response => {
      if (response.ok) {
        promote()
        onSaved?.()
      } else {
        onRefused()
      }
    })
    .catch(() => {})
}

// Marks the focused app, project or artifact as opened, once per visit: each
// guard resets when the view leaves that kind of item.
export default function useRecencyMarks({
  activeView, activeAppId, activeProjectId, activeArtifactRef, queryClient,
}) {
  const recencyMarkedAppRef = useRef(null)
  useEffect(() => {
    if (activeView !== 'canvas' || activeAppId == null) {
      recencyMarkedAppRef.current = null
      return
    }
    const appId = Number(activeAppId)
    if (!Number.isSafeInteger(appId) || appId <= 0) return
    const key = String(appId)
    if (recencyMarkedAppRef.current === key) return
    recencyMarkedAppRef.current = key
    const lastOpenedAt = new Date().toISOString()
    recordOpening({
      queryClient,
      queryKey: appQueries.keys.all,
      promoteRow: app => (
        Number(app.id) === appId ? { ...app, last_opened_at: lastOpenedAt } : app
      ),
      save: () => api.apps.markOpened(appId),
      onSaved: () => { void chatAppArtifactQueries.invalidateAll(queryClient) },
      onRefused: () => appQueries.list.invalidate(queryClient),
    })
  }, [activeAppId, activeView, queryClient])

  const recencyMarkedProjectRef = useRef(null)
  useEffect(() => {
    if (activeView !== 'project' || activeProjectId == null) {
      recencyMarkedProjectRef.current = null
      return
    }
    const projectId = String(activeProjectId)
    if (!projectId || recencyMarkedProjectRef.current === projectId) return
    recencyMarkedProjectRef.current = projectId
    // Recents are this Möbius's own projects: a remote project's opening is
    // not recorded on its owner's Möbius.
    if (parseAppSourceProjectId(projectId) || remoteProjectInvite(projectId)) return
    // A navigation-state write, so the project's content updated_at stays.
    const lastOpenedAt = new Date().toISOString()
    recordOpening({
      queryClient,
      queryKey: projectQueries.keys.all,
      promoteRow: project => (
        String(project.id) === projectId ? { ...project, last_opened_at: lastOpenedAt } : project
      ),
      save: () => api.projects.markOpened(projectId),
      onRefused: () => projectQueries.list.invalidate(queryClient),
    })
  }, [activeProjectId, activeView, queryClient])

  const recencyMarkedArtifactRef = useRef(null)
  useEffect(() => {
    if (activeView !== 'artifact' || !activeArtifactRef) {
      recencyMarkedArtifactRef.current = null
      return
    }
    const parsed = tabModel.parseArtifactTabId(activeArtifactRef)
    if (!parsed || recencyMarkedArtifactRef.current === activeArtifactRef) return
    recencyMarkedArtifactRef.current = activeArtifactRef
    if (remoteProjectInvite(parsed.projectId)) return
    const lastOpenedAt = new Date().toISOString()
    recordOpening({
      queryClient,
      queryKey: projectQueries.keys.all,
      promoteRow: project => (
        String(project.id) !== parsed.projectId ? project : {
          ...project,
          artifacts: (project.artifacts || []).map(artifact => (
            String(artifact.id) === parsed.artifactId
              ? { ...artifact, last_opened_at: lastOpenedAt }
              : artifact
          )),
        }
      ),
      save: () => api.projects.markArtifactOpened(parsed.projectId, parsed.artifactId),
      onRefused: () => projectQueries.list.invalidate(queryClient),
    })
  }, [activeArtifactRef, activeView, queryClient])
}
