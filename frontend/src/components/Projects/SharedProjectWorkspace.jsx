import { useEffect, useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import ArrowLeft from 'lucide-react/dist/esm/icons/arrow-left.mjs'
import { api, jsonOrThrow, projectDocumentUrl } from '../../api/client.js'
import { buildProjectFileArtifact, queueArtifactBuildsAfterSourceChange } from '../../lib/projectArtifacts.js'
import ArtifactWorkspace from './ArtifactWorkspace.jsx'
import ProjectThemeResource from './ProjectThemeResource.jsx'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import ProjectArtifacts from './ProjectArtifacts.jsx'
import ProjectFinder from './ProjectFinder.jsx'
import { GuestChatList, GuestChatPane } from './GuestChats.jsx'
import ProjectIdentityIcon from './ProjectIdentityIcon.jsx'
import './Projects.css'
import './ProjectShare.css'

const ROLE_LEVEL = { viewer: 0, editor: 1, maintainer: 2, owner: 3 }

function initials(name) {
  return String(name || '?').trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase()
}

// A member's view of a project someone else owns: its files, results, chats
// and people, within the member's role. It opens on the owner's Möbius (the
// shared tab, ProjectShare) and inside the member's own Möbius for a remote
// project (RemoteProject), where the API client sends its calls on to the
// owner's Möbius. `exit` is the header button: { label, icon, onClick }.
// `embedded` fits it to a shell surface instead of the whole page; `chats`
// is false where member chats are not available yet.
export default function SharedProjectWorkspace({ projectId, projectSeed, exit, embedded = false, chats = true }) {
  const queryClient = useQueryClient()
  const [error, setError] = useState('')
  const [artifactId, setArtifactId] = useState('')
  const [openChat, setOpenChat] = useState(null)

  const projectQuery = useQuery({
    queryKey: ['shared-project', projectId],
    queryFn: async () => jsonOrThrow(await api.projects.detail(projectId), 'Project failed:'),
    enabled: !!projectId,
    initialData: projectSeed || undefined,
  })
  const collaborationQuery = useQuery({
    queryKey: ['shared-project', projectId, 'collaboration'],
    queryFn: async () => jsonOrThrow(
      await api.projects.collaboration(projectId), 'Project access failed:',
    ),
    enabled: !!projectId,
    refetchInterval: 10_000,
  })
  const refetchCollaboration = collaborationQuery.refetch
  const claimsQuery = useQuery({
    queryKey: ['shared-project', projectId, 'work-claims'],
    queryFn: async () => jsonOrThrow(
      await api.projects.workClaims(projectId), 'Active work failed:',
    ),
    enabled: !!projectId,
    refetchInterval: 5_000,
  })

  useEffect(() => {
    if (!projectId) return undefined
    let active = true
    const beat = async () => {
      try {
        await api.projects.heartbeat(projectId)
        if (active) refetchCollaboration()
      } catch { /* the next real request owns auth/error feedback */ }
    }
    void beat()
    const timer = window.setInterval(beat, 25_000)
    return () => { active = false; window.clearInterval(timer) }
  }, [projectId, refetchCollaboration])

  const project = projectQuery.data
  const collaboration = collaborationQuery.data || {}
  const role = collaboration.role || 'viewer'
  const canEdit = ROLE_LEVEL[role] >= ROLE_LEVEL.editor
  const canCommit = ROLE_LEVEL[role] >= ROLE_LEVEL.maintainer
  const members = collaboration.members || []
  const claims = claimsQuery.data?.claims || []
  const claimsByActor = new Map(claims.map(claim => [String(claim.actor_key), claim]))
  const online = members.filter(member => member.online).length
  const fileSource = useMemo(() => ({
    id: `shared:${projectId}:${role}`,
    readOnly: !canEdit,
    liveSync: true,
    filesKey: nextPath => ['shared-project', projectId, 'files', nextPath],
    gitStatusKey: () => ['shared-project', projectId, 'git', 'status'],
    gitDiffKey: nextPath => ['shared-project', projectId, 'git', 'diff', nextPath],
    files: (nextPath, options) => api.projects.files(projectId, nextPath, options),
    gitStatus: options => api.projects.gitStatus(projectId, options),
    gitDiff: (nextPath, options) => api.projects.gitDiff(projectId, nextPath, options),
    ...(canCommit ? {
      initGit: () => api.projects.initGit(projectId),
      commitGit: payload => api.projects.commitGit(projectId, payload),
    } : {}),
    readFile: (nextPath, options) => api.projects.readFile(projectId, nextPath, options),
    changes: (after, options) => api.projects.changes(projectId, after, options),
    claimWork: payload => api.projects.claimWork(projectId, payload),
    releaseWork: () => api.projects.releaseWork(projectId),
    ...(canEdit ? {
      writeFile: (nextPath, content, expectedRevision, options) => (
        api.projects.writeFile(projectId, nextPath, content, expectedRevision, options)
      ),
      keepVersion: (revision, text) => api.projects.keepVersion(projectId, revision, text),
      documentUrl: projectDocumentUrl(projectId),
      writeBytes: (nextPath, bytes, expectedRevision) => (
        api.projects.writeBytes(projectId, nextPath, bytes, expectedRevision)
      ),
      createFolder: nextPath => api.projects.createFolder(projectId, nextPath),
      deleteFile: nextPath => api.projects.deleteFile(projectId, nextPath),
      move: payload => api.projects.move(projectId, payload),
    } : {}),
    invalidate: client => Promise.all([
      client.invalidateQueries({ queryKey: ['shared-project', projectId, 'files'] }),
      client.invalidateQueries({ queryKey: ['shared-project', projectId, 'git'] }),
    ]),
  }), [projectId, role, canEdit, canCommit])

  async function buildFileAsArtifact(path, builder) {
    if (!canEdit) return
    try {
      const id = await buildProjectFileArtifact(api.projects, jsonOrThrow, projectId, path, builder)
      await queryClient.invalidateQueries({ queryKey: ['projects', 'artifacts', projectId] })
      setArtifactId(id)
    } catch (cause) {
      setError(cause?.message || 'Could not build that file.')
    }
  }

  async function rebuildRegisteredArtifacts() {
    if (!canEdit) return
    const artifacts = await jsonOrThrow(
      await api.projects.artifacts(projectId),
      'Artifact refresh failed:',
    )
    const outcomes = await queueArtifactBuildsAfterSourceChange(
      artifacts,
      async artifactId => jsonOrThrow(
        await api.projects.buildArtifact(projectId, artifactId), 'Build failed:',
      ),
    )
    await queryClient.invalidateQueries({ queryKey: ['projects', 'artifacts', projectId] })
    const failed = outcomes.find(outcome => outcome.status === 'rejected')
    if (failed) throw failed.reason
  }

  const shell = `project-share${embedded ? ' project-share--embedded' : ''}`
  if (projectQuery.isLoading || collaborationQuery.isLoading) return <div className={`${shell} project-share--center`}><p role="status">Opening project…</p></div>
  if (!project || projectQuery.isError || collaborationQuery.isError) return (
    <div className={`${shell} project-share--center`}>
      <section className="project-share__join" role="alert">
        <h1>Couldn’t open this project</h1>
        <span>{projectQuery.error?.message || collaborationQuery.error?.message || 'Try the invitation again.'}</span>
        {embedded && exit && <button type="button" onClick={exit.onClick}>{exit.label}</button>}
      </section>
    </div>
  )

  const ExitIcon = exit?.icon
  return (
    <main className={shell}>
      <header className="project-share__header">
        <ProjectIdentityIcon project={project} size={36} />
        <div><strong>{project.name}</strong><small>{role} · {online} online</small></div>
        {exit && <button type="button" onClick={exit.onClick}>{ExitIcon && <ExitIcon size={16} />}<span>{exit.label}</span></button>}
      </header>
      <div className="project-share__workspace">
        {openChat ? <GuestChatPane projectId={projectId} chat={openChat} canWrite={canEdit} onBack={() => setOpenChat(null)} onError={setError} /> : artifactId ? <ArtifactWorkspace projectId={projectId} artifactId={artifactId} projectName={project.name} readOnly={!canEdit} canShareApp={false} onOpenProject={() => setArtifactId('')} /> : <ProjectFinder
          projectId={projectId}
          projectName={project.name}
          artifactTypes={project.template?.artifact_types}
          fileSource={fileSource}
          onBuildFile={canEdit ? buildFileAsArtifact : undefined}
          excludedBuilders={linkedProjectAppId(project) ? ['app'] : []}
          sourceDescription={linkedProjectAppId(project) ? 'These are the app’s linked files. Save your edits for the owner to build and update.' : undefined}
          onSourceChanged={canEdit && !linkedProjectAppId(project) ? rebuildRegisteredArtifacts : undefined}
          overview={<div className="project-share__overview">
            {linkedProjectAppId(project)
              ? <p className="project-source-notice">You’re editing the app’s shared source. The owner builds and updates the running app. Private app data is not shared here.</p>
              : <section><div className="project-share__section-head"><h2>Results</h2></div><ProjectArtifacts projectId={projectId} onOpen={setArtifactId} canBuild={canEdit} /></section>}
            {linkedProjectAppId(project) && project.artifacts?.length > 0 && <ProjectArtifacts projectId={projectId} onOpen={setArtifactId} canBuild={canEdit} />}
            {chats && <GuestChatList projectId={projectId} canStart={canEdit} onOpen={setOpenChat} onError={setError} />}
            <ProjectThemeResource projectId={projectId} linkedApp={!!linkedProjectAppId(project)} />
            <section><div className="project-share__section-head"><h2>People</h2><span>{online} online</span></div><div className="project-share__people">{members.map(member => { const claim = claimsByActor.get(member.id === 'owner' ? 'owner' : `member:${member.id}`); return <div key={member.id}><span>{initials(member.display_name)}</span><strong>{member.you ? `${member.display_name} · You` : member.display_name}</strong><small>{claim?.summary || `${member.role}${member.online ? ' · online' : ''}`}</small></div> })}{claims.filter(claim => claim.actor_kind === 'agent').map(claim => <div key={claim.id}><span>AI</span><strong>{claim.display_name}</strong><small>{claim.summary}</small></div>)}</div></section>
          </div>}
        />}
      </div>
      {error && <div className="project-share__toast" role="alert"><button type="button" aria-label="Dismiss" onClick={() => setError('')}><ArrowLeft size={14} /></button>{error}</div>}
    </main>
  )
}
