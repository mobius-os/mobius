/* Project types from Möbius's own apps that are not usable here yet. New
   project lists them so a new Möbius shows what it can make: the app is
   installed from the same window and asks for its access there, because an app's
   project types stay unavailable until the owner allows it.

   This only adds choices. Types from installed apps, whoever made them, come
   from the server's list and need no entry here. */
import { useState } from 'react'
import { useIsFetching, useQueryClient } from '@tanstack/react-query'
import { appQueries, projectQueries } from '../../hooks/queries.js'
import { installApp, installedApp } from '../../hooks/useAppInstall.js'

const LATEX = {
  id: 'latex', kind: 'latex', name: 'LaTeX document', source_app_name: 'LaTeX',
  description: 'Write documents and build them as PDFs.',
  manifestUrl: 'https://raw.githubusercontent.com/mobius-os/app-latex/main/mobius.json',
}
const WEBSITE = {
  id: 'webstudio', kind: 'web', name: 'Website', source_app_name: 'Web Studio',
  description: 'Build a website and preview it as you go.',
  manifestUrl: 'https://raw.githubusercontent.com/mobius-os/app-webstudio/main/mobius.json',
}

/* The downloads to list, each shaped like a template plus:
   - `state`: 'missing', 'installing', 'needs-access' or 'checking' (installed,
     and its types or access are still being read);
   - `appId` and `request`: what it asks for, while it needs access;
   - `error`: what kept it from getting ready;
   - `get`: installs it, or reads its access or types again when that failed.
   A download leaves the list once its own type is in `templates`. */
export function useProjectTypeDownloads(templates) {
  const { data: apps } = appQueries.list.useQuery()
  const latex = useDownload(LATEX, apps, templates)
  const website = useDownload(WEBSITE, apps, templates)
  return [latex, website].filter(Boolean)
}

/* The template a finished download became, so a choice made on the download
   stays chosen. */
export function useDownloadedTemplate(downloadKey, templates) {
  const { data: apps } = appQueries.list.useQuery()
  const type = [LATEX, WEBSITE].find(row => keyOf(row) === downloadKey)
  return type ? providedTemplate(type, apps, templates) : null
}

const keyOf = type => `download:${type.id}`

function providedTemplate(type, apps, templates) {
  const app = Array.isArray(apps) ? installedApp(apps, type.id) : null
  return (app && templates.find(template => template.source_app_id === app.id)) || null
}

function useDownload(type, apps, templates) {
  const queryClient = useQueryClient()
  const [installing, setInstalling] = useState(false)
  const [error, setError] = useState('')
  const templatesLoading = useIsFetching({ queryKey: projectQueries.templates.key }) > 0
  const app = Array.isArray(apps) ? installedApp(apps, type.id) : null
  const provided = providedTemplate(type, apps, templates) != null
  const consent = appQueries.consent.useQuery(app && !provided ? String(app.id) : null)

  async function get() {
    if (installing) return
    setInstalling(true)
    setError('')
    try {
      const { id } = await installApp(type.manifestUrl)
      // The shell also refreshes these when it hears of the install; this
      // window must not depend on that arriving.
      await Promise.all([
        appQueries.list.invalidate(queryClient),
        appQueries.consent.changed(queryClient, String(id)),
      ])
    } catch (cause) {
      // fetch reports a lost connection as a TypeError in the browser's words.
      const reason = cause instanceof TypeError ? 'Check your connection and try again.' : cause?.message
      setError(`${type.source_app_name} could not be installed. ${reason || 'Try again.'}`)
    } finally {
      setInstalling(false)
    }
  }

  if (!Array.isArray(apps) || provided) return null
  const download = { ...type, key: keyOf(type), get }
  // An install can land although its answer was lost, so its error is only
  // about an app that is still missing.
  if (!app) return { ...download, state: installing ? 'installing' : 'missing', error }
  if (consent.data?.status === 'required') {
    return { ...download, state: 'needs-access', appId: String(app.id), request: consent.data }
  }
  if (consent.isError) {
    return { ...download, state: 'missing', error: `${type.source_app_name} is installed, but its access could not be checked. Try again.`, get: consent.refetch }
  }
  if (installing || consent.isPending || templatesLoading) return { ...download, state: 'checking' }
  if (queryClient.getQueryState(projectQueries.templates.key)?.status === 'error') {
    const loadTypes = () => queryClient.invalidateQueries({ queryKey: projectQueries.templates.key })
    return { ...download, state: 'missing', error: `${type.source_app_name} is allowed, but its project types could not be loaded. Try again.`, get: loadTypes }
  }
  // Allowed, but offering no type of its own: nothing to download or answer.
  return null
}
