/* The owner's keys and requests (GET /api/keys) and installed app names, shared by Settings › Keys and the key request cards in chats and over apps. */
import { useQuery } from '@tanstack/react-query'
import { api, isSharedBrowserAuth, jsonOrThrow } from '../../api/client.js'
import { appQueries } from '../../hooks/queries.js'

export const KEYS_QUERY = ['settings', 'keys']
// Enough history to know when each app last used the key; its page lists fewer.
const USAGE_FETCHED = 50

/**
 * Keys and requests, owner only: a shared-browser guest never asks (the
 * route refuses it), so its cards stay read-only. Extra options tune when an
 * observer refetches, such as on window focus for a card over an app.
 */
export function useKeys({ enabled = true, ...options } = {}) {
  return useQuery({
    queryKey: KEYS_QUERY,
    queryFn: async ({ signal }) => jsonOrThrow(await api.keys.list({ signal }), 'Keys'),
    staleTime: 0,
    ...options,
    enabled: enabled && !isSharedBrowserAuth(),
  })
}

/**
 * One key's recent activity, newest first: traffic and the owner's answers.
 * Under KEYS_QUERY, so a change to the keys refreshes it too; a new
 * notification refreshes only the list itself (Shell.jsx).
 */
export function useKeyUsage(name, { enabled = true } = {}) {
  return useQuery({
    queryKey: [...KEYS_QUERY, 'usage', name],
    queryFn: async () => jsonOrThrow(await api.keys.usage(name, USAGE_FETCHED), 'Key use'),
    staleTime: 0,
    enabled: enabled && Boolean(name) && !isSharedBrowserAuth(),
  })
}

// Apart from KEYS_QUERY: each key change refreshes that, and this one asks mobius.you.
export const RECOVERY_QUERY = ['settings', 'keys-recovery']

/**
 * Whether a forgotten vault password can be reset by an emailed code
 * (``available``, else ``reason``) and whether that is on. Owner only.
 */
export function useVaultRecovery({ enabled = true } = {}) {
  return useQuery({
    queryKey: RECOVERY_QUERY,
    queryFn: async ({ signal }) => jsonOrThrow(await api.keys.recovery({ signal }), 'Email reset'),
    staleTime: 30_000,
    retry: false,
    enabled: enabled && !isSharedBrowserAuth(),
  })
}

/**
 * Two installed apps may share a name; a grant or request must still say
 * which one it is, so a shared name carries the app's number. Kept here, not
 * with the Keys wording (keysSettingsText.js), because the shell loads this
 * module at start and that wording only with a key card or Settings › Keys.
 */
export function distinctAppNames(apps) {
  const counts = {}
  for (const app of apps) counts[app.name] = (counts[app.name] || 0) + 1
  return apps.map(app => (counts[app.name] > 1 ? { ...app, name: `${app.name} (#${app.id})` } : app))
}

/** Installed apps by numeric id: names and slugs can be reused. */
export function useAppNames() {
  const appsQuery = appQueries.list.useQuery()
  const apps = distinctAppNames((appsQuery.data || [])
    .filter(app => Number.isInteger(app.id))
    .map(app => ({ id: app.id, name: app.name || app.slug || `App ${app.id}` })))
    .sort((a, b) => a.name.localeCompare(b.name))
  return { apps, names: Object.fromEntries(apps.map(app => [app.id, app.name])) }
}
