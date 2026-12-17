// What a member may do in a project someone else owns. The project's owner
// decides every request (routes/projects `_project_for`); these only keep the
// screen from offering what the member's role will be refused.
import { api } from '../api/client.js'
import { keepProjectVersion, projectDocumentUrl, writeProjectFile } from '../api/projectFiles.js'

const ROLE_LEVEL = { viewer: 0, editor: 1, maintainer: 2, owner: 3 }

export function roleAllows(role, needed) {
  return (ROLE_LEVEL[role] ?? 0) >= ROLE_LEVEL[needed]
}

export function projectCollaborationKey(projectId) {
  return ['projects', 'collaboration', String(projectId)]
}

// The project's files as a member's role reaches them (ProjectFinder's
// `fileSource`): everyone reads and follows changes, an editor writes, a
// maintainer also commits.
export function memberFileSource(projectId, role) {
  const canEdit = roleAllows(role, 'editor')
  return {
    // One source whatever the role: a new role keeps the open file and
    // its unsaved typing (ProjectFinder resets only for another source).
    id: `member:${projectId}`,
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
