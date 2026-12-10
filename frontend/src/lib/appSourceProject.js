const PREFIX = 'app-source:'

export function appSourceProjectId(appId) {
  return `${PREFIX}${String(appId)}`
}

export function parseAppSourceProjectId(projectId) {
  const value = String(projectId ?? '')
  if (!value.startsWith(PREFIX)) return null
  const appId = value.slice(PREFIX.length)
  return appId ? appId : null
}

// The editor's change hook (ProjectFinder `onSourceChanged`) for an app's
// source that publishes on change. Typing saves itself on every pause, so it
// never publishes by itself: half-written code would go live as its own
// revision. It waits for Build & update app, which AppSourceWorkspace offers
// while the source has saved changes the running app lacks; a finished
// action (an upload, a move, a new file) still publishes, and with it any
// typing saved before.
export function publishAppSourceChanges(publish) {
  return async (_path, { typing = false } = {}) => { if (!typing) await publish() }
}

// Only explicitly linked Projects can apply changes to an installed app.
export function linkedProjectAppId(project) {
  const imported = project?.template?.imported_from
  if (imported?.management !== 'linked' || imported.kind !== 'app' || imported.id == null) return null
  return String(imported.id) || null
}

export function projectImportSource(sources, kind, id) {
  if (sources?.management !== 'linked') return null
  const rows = kind === 'app' ? sources?.apps : kind === 'artifact' ? sources?.artifacts : []
  return rows?.find(source => String(source.id) === String(id)) || null
}
