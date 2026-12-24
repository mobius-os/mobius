// What a member may do in a project someone else owns. The project's owner
// decides every request (routes/projects `_project_for`); these only keep the
// screen from offering what the member's role will be refused.
import { api, isEphemeralAuth } from '../api/client.js'
import { keepProjectVersion, projectDocumentUrl, writeProjectFile } from '../api/projectFiles.js'
import { guestTypingScope } from './typingCopies.js'

const ROLE_LEVEL = { viewer: 0, editor: 1, maintainer: 2, owner: 3 }

export function roleAllows(role, needed) {
  return (ROLE_LEVEL[role] ?? 0) >= ROLE_LEVEL[needed]
}

export function projectCollaborationKey(projectId) {
  return ['projects', 'collaboration', String(projectId)]
}

// The project's files as a member's role reaches them (ProjectFinder's
// `fileSource`): everyone reads and follows changes, an editor writes, a
// maintainer also commits. `memberId` is theirs, once known: a link guest's
// unsaved typing is kept for it (lib/typingCopies.js).
export function memberFileSource(projectId, role, memberId = '') {
  const canEdit = roleAllows(role, 'editor')
  return {
    id: `member:${projectId}:${role}`,
    ...(isEphemeralAuth() ? { typingScope: guestTypingScope(projectId, memberId) } : {}),
    readOnly: !canEdit,
    liveSync: true,
    filesKey: nextPath => ['projects', 'files', projectId, nextPath],
    gitStatusKey: () => ['projects', 'git', projectId, 'status'],
    gitDiffKey: nextPath => ['projects', 'git', projectId, 'diff', nextPath],
    files: (nextPath, options) => api.projects.files(projectId, nextPath, options),
    gitStatus: options => api.projects.gitStatus(projectId, options),
    gitDiff: (nextPath, options) => api.projects.gitDiff(projectId, nextPath, options),
    ...(roleAllows(role, 'maintainer') ? {
      initGit: () => api.projects.initGit(projectId),
      commitGit: payload => api.projects.commitGit(projectId, payload),
    } : {}),
    readFile: (nextPath, options) => api.projects.readFile(projectId, nextPath, options),
    search: (query, cursor, options) => api.projects.search(projectId, query, cursor, options),
    changes: (after, options) => api.projects.changes(projectId, after, options),
    claimWork: payload => api.projects.claimWork(projectId, payload),
    releaseWork: () => api.projects.releaseWork(projectId),
    ...(canEdit ? {
      writeFile: (nextPath, content, expectedRevision, options) => (
        writeProjectFile(projectId, nextPath, content, expectedRevision, options)
      ),
      keepVersion: (revision, text) => keepProjectVersion(projectId, revision, text),
      documentUrl: projectDocumentUrl(projectId),
      writeBytes: (nextPath, bytes, expectedRevision) => (
        api.projects.writeBytes(projectId, nextPath, bytes, expectedRevision)
      ),
      createFolder: nextPath => api.projects.createFolder(projectId, nextPath),
      deleteFile: nextPath => api.projects.deleteFile(projectId, nextPath),
      move: payload => api.projects.move(projectId, payload),
    } : {}),
    invalidate: client => Promise.all([
      client.invalidateQueries({ queryKey: ['projects', 'files', projectId] }),
      client.invalidateQueries({ queryKey: ['projects', 'git', projectId] }),
    ]),
  }
}

// The question recovering a project asks when people joined it by link
// (409 link_access_choice: { link_members, open_links, unclear_invites:
// older ones nothing says were links or sent to an @handle }), for `chooseDialog`:
// 'keep' or 'end' (the `link_access` recovering takes); Cancel, Escape or a
// press outside recovers nothing.
export function linkAccessQuestion({ link_members: people = 0, open_links: links = 0, unclear_invites: unclear = 0 } = {}) {
  const older = `${unclear} unused older ${unclear === 1 ? 'invitation' : 'invitations'} may have been sent to an @handle or be a link anyone can use: Möbius didn’t record which.`
  if (!people && !links) {
    const it = unclear === 1 ? 'it' : 'them'
    return {
      title: unclear === 1 ? 'Keep an older invitation?' : 'Keep older invitations?',
      message: `${older} If you leave ${it} out, ${unclear === 1 ? 'it stops' : 'they stop'} working and you can invite again.`,
      choices: [
        { value: 'end', label: `Recover without ${it}`, tone: 'danger' },
        { value: 'keep', label: `Keep ${it}` },
      ],
    }
  }
  const who = [
    people ? `${people} ${people === 1 ? 'person' : 'people'} joined by link` : '',
    links ? `${links} invite ${links === 1 ? 'link hasn’t' : 'links haven’t'} been used yet` : '',
  ].filter(Boolean).join(', and ')
  return {
    title: 'Bring back people who joined by link?',
    message: unclear
      ? `Before you deleted this project, ${who}. ${older} If you leave them out, people who joined by link lose access, their private chats are deleted, and the links and older invitations stop working. People who joined by @handle come back either way.`
      : `Before you deleted this project, ${who}. If you leave them out, they lose access, their private chats are deleted and the links stop working. People you invited by @handle come back either way.`,
    choices: [
      { value: 'end', label: 'Recover without them', tone: 'danger' },
      { value: 'keep', label: 'Bring them back' },
    ],
  }
}
