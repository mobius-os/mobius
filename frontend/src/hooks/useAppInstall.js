/* Installing a Store app from the shell. Installing never grants an app anything: it asks what it may
   do the first time it opens, or in New project when its project type is wanted there. */
import { useCallback, useRef, useState } from 'react'
import { apiFetch } from '../api/client.js'
import { detailToMessage } from '../lib/errorDetail.js'

// The installed app a Store package id names, or null.
export function installedApp(apps, id) {
  return apps.find(app => app.slug === id || app.source_manifest?.id === id) || null
}

// Installs one package, or throws with the server's reason.
export async function installApp(manifestUrl) {
  const response = await apiFetch('/apps/install', { method: 'POST', body: JSON.stringify({ manifest_url: manifestUrl }), timeoutMs: 120_000 })
  const data = await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(detailToMessage(data.detail, 'The app could not be installed.'))
  return data
}

/* One tap installs the app on a guide card. The shell refreshes its own app list after an install, so
   the card turns to Installed on its own. Each app tracks its own install, so several can run at once. */
export function useAppInstall(catalog) {
  const [status, setStatus] = useState({})
  const running = useRef(new Set())

  const install = useCallback(async id => {
    const item = catalog?.get(id)
    if (!item?.manifest_url || running.current.has(id)) return
    running.current.add(id)
    setStatus(current => ({ ...current, [id]: { state: 'installing' } }))
    let next
    try {
      const data = await installApp(item.manifest_url)
      next = { state: 'installed', warnings: Array.isArray(data.warnings) ? data.warnings : [] }
    } catch (error) {
      next = { state: 'error', error: error.message || 'The app could not be installed.' }
    }
    running.current.delete(id)
    setStatus(current => ({ ...current, [id]: next }))
  }, [catalog])

  const statusOf = useCallback(id => status[id] || null, [status])
  return { statusOf, install }
}
