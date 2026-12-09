import { useEffect, useMemo, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Chat as MessageSquare, ChatCompose as MessageSquarePlus, Members as Users } from '@openai/apps-sdk-ui/components/Icon'
import { api, jsonOrThrow } from '../../api/client.js'
import { useHistoryDismiss } from '../../hooks/useHistoryDismiss.jsx'
import { projectQueries } from '../../hooks/queries.js'
import { buildProjectFileArtifact, queueArtifactBuildsAfterSourceChange } from '../../lib/projectArtifacts.js'
import { liveProjectChat, projectChatActionsFor } from '../../lib/projectChats.js'
import { guestChatByline, guestChatsQuery } from '../../lib/projectGuestChats.js'
import { memberFileSource, roleAllows } from '../../lib/projectMembership.js'
import ProjectThemeResource, { ProjectThemeSourceView } from './ProjectThemeResource.jsx'
import { linkedProjectAppId } from '../../lib/appSourceProject.js'
import ProjectArtifacts from './ProjectArtifacts.jsx'
import ProjectChatList from './ProjectChatList.jsx'
import ProjectFinder from './ProjectFinder.jsx'
import ProjectIdentityIcon from './ProjectIdentityIcon.jsx'
import ProjectCollaborationPanel from './ProjectCollaborationPanel.jsx'
import ProjectActivityPanel from './ProjectActivityPanel.jsx'
import ProjectGitPanel from './ProjectGitPanel.jsx'
import ProjectClashes from './ProjectClashes.jsx'
import LiveCopyStatus from './LiveCopyStatus.jsx'
import './Projects.css'

// A project is one ordered workspace: artifacts and conversations give context
// to the source tree below them, while the selected file owns the preview pane.
// An artifact itself is not viewed here: it opens in its own independent tab.
//
// `membership` is set for a project someone else owns that this Möbius's
// owner joined (a remote project, RemoteProject): `{ role, ownerHandle,
// members }`. The screen then offers what that role may do on the owner's
// Möbius and leaves out the owner's own controls (renaming, sharing, the
// owner's chats and agents, the GitHub connection); its Chats are the
// member's own and those others shared (routes/project_guest_chats).
export default function ProjectWorkspace({
  project,
  linkedApp,
  onOpenApp,
  onOpenChat,
  liveChatById,
  onCreateChat,
  pinnedChatIds,
  chatActions,
  onOpenArtifact,
  entryFile,
  onEntryFileHandled,
  startRenaming = false,
  onRename,
  onRenameEnd,
  membership = null,
}) {
  const member = membership != null
  const canEdit = !member || roleAllows(membership.role, 'editor')
  const isAppProject = !!(linkedApp || linkedProjectAppId(project))
  // A project shared with this Möbius by @handle and accepted as a live copy:
  // an ordinary project here, kept in step with theirs (live_copy_sync).
  const liveCopy = project.template?.live_copy || null
  const [error, setError] = useState('')
  const [renaming, setRenaming] = useState(false)
  const [renameValue, setRenameValue] = useState(project.name)
  const [renameBusy, setRenameBusy] = useState(false)
  const [creatingChat, setCreatingChat] = useState(false)
  const [collaborationOpen, setCollaborationOpen] = useState(false)
  const [activityOpen, setActivityOpen] = useState(false)
  const [themeOpen, setThemeOpen] = useState(false)
  const themeHistory = useHistoryDismiss(() => setThemeOpen(false))
  const collaborationHistory = useHistoryDismiss(() => setCollaborationOpen(false))
  const activityHistory = useHistoryDismiss(() => setActivityOpen(false))
  const [gitOpen, setGitOpen] = useState(false)
  const [requestedFile, setRequestedFile] = useState(null)
  const renameInputRef = useRef(null)
  const queryClient = useQueryClient()

  const ownerChatsQuery = useQuery({
    queryKey: projectQueries.keys.chats(project.id),
    queryFn: async () => {
      const rows = await jsonOrThrow(await api.projects.chats(project.id), 'Project chats failed:')
      return Array.isArray(rows) ? rows : []
    },
    initialData: Array.isArray(project.chats) ? project.chats : undefined,
    enabled: !member,
  })
  const memberChatsQuery = useQuery({ ...guestChatsQuery(project.id), enabled: member })
  const chatsQuery = member ? memberChatsQuery : ownerChatsQuery
  const chats = chatsQuery.data || []
  const fileSource = useMemo(
    () => (member ? memberFileSource(project.id, membership.role) : undefined),
    [member, project.id, membership?.role],
  )
  const claimsQuery = useQuery({
    queryKey: projectQueries.keys.workClaims(project.id),
    queryFn: async () => jsonOrThrow(
      await api.projects.workClaims(project.id), 'Active work failed:',
    ),
    refetchInterval: 10_000,
  })
  const activeWorkCount = claimsQuery.data?.claims?.length || 0
  const collaborationQuery = useQuery({
    queryKey: ['projects', 'collaboration', project.id],
    queryFn: async () => jsonOrThrow(
      await api.projects.collaboration(project.id), 'Project access failed:',
    ),
    enabled: Boolean(chatActions?.onRemoveFromProject),
  })
  const projectChatActions = projectChatActionsFor(chatActions, collaborationQuery.data)

  useEffect(() => {
    setError('')
    setRenaming(false)
    setRequestedFile(null)
  }, [project.id])

  useEffect(() => {
    if (!renaming) setRenameValue(project.name)
  }, [project.name, renaming])

  useEffect(() => {
    if (!startRenaming) return
    setRenameValue(project.name)
    setRenaming(true)
    const frame = requestAnimationFrame(() => renameInputRef.current?.select())
    return () => cancelAnimationFrame(frame)
  }, [project.id, project.name, startRenaming])

  async function saveProjectName() {
    if (renameBusy) return
    const next = renameValue.trim()
    if (!next || next === project.name) {
      setRenameValue(project.name)
      setRenaming(false)
      onRenameEnd?.()
      return
    }
    setRenameBusy(true)
    setError('')
    try {
      await onRename?.(next)
      setRenaming(false)
      onRenameEnd?.()
    } catch (cause) {
      setError(cause?.message || 'Could not rename this project.')
      requestAnimationFrame(() => renameInputRef.current?.focus())
    } finally {
      setRenameBusy(false)
    }
  }

  async function createChat(options) {
    if (creatingChat) return
    setCreatingChat(true)
    setError('')
    try {
      await onCreateChat?.(options)
    } catch (cause) {
      setError(cause?.message || 'Could not create a project chat.')
    } finally {
      setCreatingChat(false)
    }
  }

  // Turn a file the owner picked in the finder into a build artifact. The finder
  // already decided the builder from the extension; the id is derived from the
  // path so re-running "build as …" on the same file reuses one artifact rather
  // than piling up duplicates. Then build it and open it in its own viewer.
  async function buildFileAsArtifact(path, builder) {
    setError('')
    try {
      const id = await buildProjectFileArtifact(api.projects, jsonOrThrow, project.id, path, builder)
      queryClient.invalidateQueries({ queryKey: projectQueries.keys.artifacts(project.id) })
      onOpenArtifact?.(id)
    } catch (cause) {
      setError(cause?.message || 'Could not build that file.')
    }
  }

  // Registered artifacts are the durable live views of this source tree. A
  // deliberate Save queues every idle artifact so edits to dependencies (CSS,
  // data.js, images) refresh the owning output just like edits to its entry.
  // Generated artifact files stay outside versioned source by backend contract.
  async function rebuildRegisteredArtifacts() {
    const artifacts = await jsonOrThrow(
      await api.projects.artifacts(project.id),
      'Artifact refresh failed:',
    )
    const outcomes = await queueArtifactBuildsAfterSourceChange(
      artifacts,
      async artifactId => jsonOrThrow(
        await api.projects.buildArtifact(project.id, artifactId), 'Build failed:',
      ),
    )
    await queryClient.invalidateQueries({ queryKey: projectQueries.keys.artifacts(project.id) })
    const failed = outcomes.find(outcome => outcome.status === 'rejected')
    if (failed) throw failed.reason
  }

  return (
    <section className="project-workspace" aria-label={`${project.name} project`}>
      <div className="project-workspace__bar">
        <div className="project-workspace__identity">
          <ProjectIdentityIcon project={project} size={32} />
          {member ? (
            <div className="project-workspace__title project-workspace__title--member">
              <span>{project.name}</span>
              <small>{`@${membership.ownerHandle}’s project · ${membership.role[0].toUpperCase()}${membership.role.slice(1)}`}</small>
            </div>
          ) : renaming ? (
            <form className="project-workspace__rename" onSubmit={event => { event.preventDefault(); renameInputRef.current?.blur() }}>
              <input
                ref={renameInputRef}
                value={renameValue}
                maxLength={256}
                aria-label="Project name"
                disabled={renameBusy}
                onChange={event => setRenameValue(event.target.value)}
                onBlur={() => void saveProjectName()}
                onKeyDown={event => {
                  if (event.key !== 'Escape' || renameBusy) return
                  event.preventDefault()
                  setRenameValue(project.name)
                  setRenaming(false)
                  onRenameEnd?.()
                }}
              />
            </form>
          ) : (
            <button
              type="button"
              className="project-workspace__title"
              title="Rename project"
              aria-label={`Rename ${project.name}`}
              onClick={() => { setRenameValue(project.name); setRenaming(true) }}
            >
              <span>{project.name}</span>
            </button>
          )}
        </div>

        <div className="project-workspace__actions">
          {member ? null : liveCopy
            ? <LiveCopyStatus className="project-workspace__collaborate" projectId={project.id} handle={liveCopy.from_handle} />
            : <button type="button" className="project-workspace__collaborate" aria-label="Share project" aria-expanded={collaborationOpen} onClick={() => { collaborationHistory.open(); setCollaborationOpen(true) }}><Users width={17} height={17} aria-hidden="true" /><span>Share</span></button>}
          <button type="button" className="project-workspace__collaborate" aria-label="Project activity" aria-expanded={activityOpen} onClick={() => { activityHistory.open(); setActivityOpen(true) }}><span>Activity{activeWorkCount ? ` · ${activeWorkCount}` : ''}</span></button>
        </div>

      </div>

      {isAppProject && !linkedApp && !member && <p className="project-source-notice">The linked app is unavailable. Source files are preserved; updating is unavailable.</p>}
      {error && <p className="projects-error" role="alert">{error}</p>}
      {canEdit && <ProjectClashes projectId={project.id} />}

      <div className="project-workspace__view">
        <div className="project-workspace__files" inert={themeOpen || undefined} aria-hidden={themeOpen || undefined}>
        <ProjectFinder
          projectId={project.id}
          projectName={project.name}
          artifactTypes={project.template?.artifact_types}
          fileSource={fileSource}
          onBuildFile={canEdit ? buildFileAsArtifact : undefined}
          excludedBuilders={isAppProject ? ['app'] : []}
          sourceDescription={!isAppProject ? undefined : member
            ? 'These are the app’s linked files. Save your edits for the owner to build and update.'
            : 'Open app to use the running version. Save edits here, then Build & update app when ready.'}
          onSourceChanged={isAppProject || !canEdit ? undefined : rebuildRegisteredArtifacts}
          requestedFile={requestedFile}
          entryFile={entryFile}
          onEntryFileHandled={onEntryFileHandled}
          onOpenGit={member ? undefined : () => setGitOpen(true)}
          resources={<ProjectThemeResource onOpen={() => { themeHistory.open(); setThemeOpen(true) }} />}
          overview={(
            <div className="project-overview" aria-label="Project overview">
              <section className="project-overview__section" aria-labelledby={`project-artifacts-heading-${project.id}`}>
                <header className="project-overview__heading">
                  <h2 id={`project-artifacts-heading-${project.id}`}>Results</h2>
                </header>
                <ProjectArtifacts
                  projectId={project.id}
                  linkedApp={linkedApp}
                  onOpenApp={onOpenApp}
                  canBuild={canEdit}
                  onOpen={artifactId => onOpenArtifact?.(artifactId)}
                  onEditSource={path => setRequestedFile({ path, key: Date.now() })}
                />
              </section>

              <section className="project-overview__section" aria-labelledby={`project-chats-heading-${project.id}`}>
                <header className="project-overview__heading">
                  <h2 id={`project-chats-heading-${project.id}`}>Chats</h2>
                  {canEdit && <button
                    type="button"
                    className="project-overview__action"
                    aria-label={creatingChat ? 'Creating chat…' : 'New chat'}
                    title="New chat"
                    disabled={creatingChat}
                    onClick={() => void createChat()}
                  >
                    <MessageSquarePlus width={16} height={16} aria-hidden="true" /><span>New chat</span>
                  </button>}
                </header>
                {!member && project.template?.actions?.length > 0 && <div className="project-overview__prompts" aria-label="Project app suggestions">{project.template.actions.map(action => (
                  <button type="button" key={action.id} disabled={creatingChat} onClick={() => void createChat({ title: action.name, prompt: action.prompt })}>{action.name}</button>
                ))}<small>Opens a draft for you to review and send.</small></div>}
                {chatsQuery.isLoading ? (
                  <p className="projects-empty" role="status">Loading chats…</p>
                ) : chatsQuery.isError ? (
                  <div className="projects-empty" role="alert"><p>{member && chatsQuery.error?.message ? chatsQuery.error.message : 'Chats are unavailable.'}</p><button type="button" onClick={() => chatsQuery.refetch()}>Try again</button></div>
                ) : chats.length === 0 ? (
                  <p className="projects-empty">{!member
                    ? 'Describe what you want to make in a new chat. It can work with all the files in this project.'
                    : canEdit
                      ? 'Ask your assistant about this project. Your chats are yours unless you share them.'
                      : 'Chats others share with the project appear here.'}</p>
                ) : member ? (
                  <div className="project-chats__list">
                    {chats.map(chat => (
                      <button type="button" key={chat.id} className="project-chats__row" onClick={() => onOpenChat?.(chat)}>
                        <MessageSquare width={16} height={16} aria-hidden="true" />
                        <span><strong>{chat.title}</strong><small>{guestChatByline(chat)}</small></span>
                      </button>
                    ))}
                  </div>
                ) : (
                  <ProjectChatList
                    chats={chats.map(row => liveProjectChat(row, liveChatById?.get(String(row.id))))}
                    pinnedChatIds={pinnedChatIds}
                    chatActions={projectChatActions}
                    onOpenChat={chat => onOpenChat?.(chat)}
                    onError={setError}
                  />
                )}
              </section>
            </div>
          )}
        />
        </div>
        {themeOpen && <div className="project-workspace__resource-view"><ProjectThemeSourceView projectId={project.id} linkedApp={isAppProject} onClose={themeHistory.close} /></div>}
      </div>
      {collaborationOpen && <ProjectCollaborationPanel project={project} onClose={collaborationHistory.close} onOpenGithub={() => { collaborationHistory.close(); setGitOpen(true) }} />}
      {activityOpen && <ProjectActivityPanel project={project} membership={membership} onClose={activityHistory.close} />}
      {gitOpen && <ProjectGitPanel project={project} onOpenChat={onOpenChat} onClose={() => setGitOpen(false)} />}
    </section>
  )
}
