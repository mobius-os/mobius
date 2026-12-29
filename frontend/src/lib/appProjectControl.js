function requireRows(value, label) {
  if (!Array.isArray(value)) throw new Error(`${label} returned an invalid response.`)
  return value
}

function isAppRuntimeProject(project, appId) {
  if (!project || typeof project !== 'object') return false
  const template = project.template
  const linkedSource = template?.imported_from?.management === 'linked'
  return !linkedSource && String(project.source_app_id) === String(appId)
}

function appRuntimeProjectView(project) {
  return {
    id: typeof project.id === 'string' ? project.id : String(project.id ?? ''),
    name: typeof project.name === 'string' ? project.name : '',
    color: typeof project.color === 'string' ? project.color : null,
    project_type: typeof project.project_type === 'string' ? project.project_type : '',
    template: {
      id: typeof project.template?.id === 'string' ? project.template.id : '',
    },
    updated_at: typeof project.updated_at === 'string' ? project.updated_at : null,
  }
}

/**
 * Execute the Projects runtime contract for one attributed installed app.
 *
 * AppCanvas proves which app window sent the request. This controller keeps
 * the remaining ownership rule in one place for both the workspace and the
 * standalone host: apps may enumerate, migrate, create, and open only projects
 * and templates attributed to that same installed app.
 */
export async function handleAppProjectsRequest({
  app,
  client,
  readJson,
  browseProjects,
  openProject,
  publishProjects = () => {},
  onProjectCreated = () => {},
  randomUUID = () => globalThis.crypto.randomUUID(),
}, request) {
  if (app?.id == null) throw new Error('This app is no longer installed.')

  const readRows = async (response, label) => requireRows(
    await readJson(await response, `${label}:`),
    label,
  )
  const authorizedProjects = rows => rows.filter(
    row => isAppRuntimeProject(row, app.id),
  )
  const readProjects = async () => {
    const rows = await readRows(client.list(), 'Project discovery failed')
    publishProjects(rows)
    return rows
  }

  // An app can promote only its own eligible creations (its declared
  // `contributes.creations`): the server lists those of every declaring app,
  // and this keeps the ones of the attributed app. The owner API stays in the
  // attributed host; no owner credential enters the app frame.
  if (request.action === 'import-sources' || request.action === 'import-source') {
    if (!app.contributes?.creations?.sources) throw new Error('Source import is unavailable to this app.')
    const catalog = await readJson(await client.importSources(), 'Source discovery failed:')
    if (catalog?.management !== 'linked') {
      if (request.action === 'import-sources') return []
      throw new Error('Add to Projects is waiting for the server update.')
    }
    const sources = requireRows(catalog.artifacts, 'Source discovery').filter(row => (
      row.kind === 'artifact' && String(row.catalog_app_id) === String(app.id)
    ))
    if (request.action === 'import-sources') {
      return sources.map(row => ({ id: String(row.id), name: String(row.name || '') }))
    }
    const source = sources.find(row => String(row.id) === request.sourceId)
    if (!source) throw new Error('This item is already managed or is not an eligible builder output. Refresh and try again.')
    const project = await readJson(await client.importSource({
      kind: 'artifact', source_id: source.id, catalog_app_id: Number(app.id),
    }), 'Add to Projects failed:')
    const imported = project?.template?.imported_from
    if (imported?.management !== 'linked' || imported.kind !== 'artifact'
      || String(imported.id) !== String(source.id)) {
      throw new Error('The server did not return a linked Project for this item.')
    }
    // The successful import already returned the linked Project. Open it
    // without making completion depend on a second network request.
    onProjectCreated(project)
    openProject(project)
    return appRuntimeProjectView(project)
  }

  if (request.action === 'browse') {
    browseProjects()
    return { opened: true }
  }

  if (request.action === 'templates') {
    const rows = await readRows(client.templates(), 'Project templates failed')
    return rows.filter(row => String(row.source_app_id) === String(app.id)).map(row => ({
      key: row.key,
      id: row.id,
      name: row.name,
      description: row.description || '',
      kind: row.kind || '',
    }))
  }

  const projects = await readProjects()
  const ownedProjects = authorizedProjects(projects)
  if (request.action === 'list') return ownedProjects.map(appRuntimeProjectView)

  if (request.action === 'open') {
    const project = ownedProjects.find(row => String(row.id) === request.projectId)
    if (!project) throw new Error('That project is unavailable to this app.')
    openProject(project)
    return appRuntimeProjectView(project)
  }

  if (request.action !== 'create') throw new Error('Unsupported Projects request.')
  const templates = await readRows(client.templates(), 'Project templates failed')
  const template = templates.find(row => (
    String(row?.source_app_id) === String(app.id)
    && row.key === request.templateId
  ))
  if (!template) throw new Error('That project type is unavailable to this app.')
  const project = await readJson(await client.create({
    name: request.name || `Untitled ${template.name.toLowerCase()}`,
    template_id: template.key,
    recovery_request_id: randomUUID(),
  }), 'Project creation failed:')
  if (!isAppRuntimeProject(project, app.id)) {
    throw new Error('The created project is unavailable to this app.')
  }
  const updated = [
    project,
    ...projects.filter(row => String(row.id) !== String(project.id)),
  ]
  publishProjects(updated)
  onProjectCreated(project)
  openProject(project)
  return appRuntimeProjectView(project)
}
