import { createContext, useCallback, useContext, useSyncExternalStore } from 'react'
import { hashKey, useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, isSharedBrowserAuth, jsonOrThrow as readJson } from '../api/client.js'
import { appTokenRefreshInterval } from '../lib/appToken.js'
import {
  chatListKey,
  chatListReads,
  fetchChatList,
  loadMoreChatList,
  useChatListPaging,
  useChatListQuery,
  useChatRowsPresent,
} from './chatListQuery.js'
import { waitingPaymentsRefresh, withoutPayment } from '../lib/creditsPayment.js'
import { readDegradedReason } from '../lib/dataFloor.js'

function jsonOrThrow(res, label) {
  if (!res.ok) throw new Error(`${label} ${res.status}`)
  return res.json()
}

const themeKey = ['theme']
const themeModeKey = ['theme-mode']
const setupStatusKey = ['auth', 'setup', 'status']
const settingsKey = ['settings']
const providerUsageRootKey = ['settings', 'provider-usage']
const providerUsageKey = (provider) => [...providerUsageRootKey, provider]
const appsKey = ['apps']
// Its own root, not under ['apps']: that prefix has stream-owned defaults that
// stop a list refetching on mount, and it is persisted to disk. This list must
// be fresh every time the Apps screen opens.
const uninstalledAppsKey = ['uninstalled-apps']
const chatAppArtifactsRootKey = ['chat-app-artifacts']
const chatAppArtifactsKey = chatId => [
  ...chatAppArtifactsRootKey,
  String(chatId || ''),
]
const projectsKey = ['projects']
const projectTemplatesKey = ['projects', 'templates']
const chatsKey = chatListKey
const chatUsageRootKey = ['chat-usage']
const chatUsageKey = chatId => [...chatUsageRootKey, chatId]
const chatContextSizesKey = chatId => ['chat-context-sizes', chatId]
const chatCurrentUsageRootKey = ['chat-current-usage']
const chatCurrentUsageKey = (chatId, provider, providerSessionId) => [
  ...chatCurrentUsageRootKey,
  chatId,
  provider,
  providerSessionId,
]
const providersStatusKey = ['auth', 'providers', 'status']
const modelRegistryKey = ['models', 'registry']
const modelPrefsKey = ['owner', 'model-prefs']
const walkthroughKey = ['owner', 'walkthrough']
const versionKey = ['version']
const platformStatusKey = ['platform', 'status']
const platformAutoUpdateKey = ['platform', 'auto-update']
const platformVersionKey = ['platform', 'version']
const platformEditModeKey = ['platform', 'edit-mode']

async function fetchTheme() {
  const res = await api.theme.get()
  return jsonOrThrow(res, 'theme fetch failed:')
}

function useThemeQuery() {
  return useQuery({
    queryKey: themeKey,
    queryFn: fetchTheme,
    staleTime: 60_000,
  })
}

async function fetchSetupStatus() {
  const res = await api.auth.setup.status()
  if (!res.ok) {
    const error = new Error(`setup status fetch failed: ${res.status}`)
    error.reason = await readDegradedReason(res)
    throw error
  }
  return res.json()
}

function useSetupStatusQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: setupStatusKey,
    queryFn: fetchSetupStatus,
    enabled,
    staleTime: 60_000,
    retry: 0,
  })
}

async function fetchSettings() {
  const res = await api.settings.get()
  return jsonOrThrow(res, 'settings fetch failed:')
}

// Providers whose next read is the owner pressing Refresh: the server may hold
// an idle provider's reading for minutes otherwise.
const usageRefreshes = new Set()

async function fetchProviderUsage(provider) {
  const res = await api.settings.providerUsage(provider, { refresh: usageRefreshes.delete(provider) })
  return jsonOrThrow(res, 'provider usage fetch failed:')
}

// The Möbius credit meter is the owner's account balance, so no surface
// (Settings, the composer meter, a limit card) asks for it in a shared-browser
// guest session.
const ownerOnlyUsage = provider => provider === 'mobius' && isSharedBrowserAuth()

// A provider can refuse its usage read for a few minutes. While it does, or an
// older reading stands in, an open gauge asks again instead of staying blank
// until the next turn or window focus. The server answers from its own backoff
// meanwhile, so a refusing service gets no extra probes. Any other missing
// reading (a plan without limits, say) is not asked for again.
export const USAGE_RECOVERY_INTERVAL_MS = 60_000
export function usageRecoveryInterval(snapshot) {
  return snapshot?.refused || snapshot?.stale ? USAGE_RECOVERY_INTERVAL_MS : false
}

function useProviderUsageQuery(provider, { enabled = true } = {}) {
  return useQuery({
    queryKey: providerUsageKey(provider),
    queryFn: () => fetchProviderUsage(provider),
    enabled: enabled && Boolean(provider) && !ownerOnlyUsage(provider),
    // A new chat or a return to Möbius must check the provider again. The
    // server coalesces probes, so this does not poll the rate-limited service.
    staleTime: 0,
    refetchOnWindowFocus: true,
    refetchInterval: query => usageRecoveryInterval(query.state.data),
    retry: 0,
  })
}

function useSettingsQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: settingsKey,
    queryFn: fetchSettings,
    enabled,
    // Settings is persisted to IndexedDB (see queryClient.js), so the
    // panel paints the cached provider config + CLI versions the instant
    // it opens — the hydrated cache is what gives the instant render. We
    // Override the client's 30-second default so instant paint is immediately
    // followed by a background refetch: true stale-while-revalidate. A
    // non-zero staleTime would suppress the on-mount refetch and let the
    // cached value sit stale for minutes, which is "cached but never
    // refreshes", not offline-first.
    staleTime: 0,
  })
}

async function fetchApps({ signal, timeoutMs, cache } = {}) {
  const res = await api.apps.list({ signal, timeoutMs, cache })
  const data = await jsonOrThrow(res, 'apps fetch failed:')
  return Array.isArray(data) ? data : []
}

async function fetchChatAppArtifacts(chatId, { signal } = {}) {
  const res = await api.apps.chatArtifacts(chatId, { signal })
  const data = await jsonOrThrow(res, 'chat app artifacts fetch failed:')
  return Array.isArray(data) ? data : []
}

function useChatAppArtifactsQuery(chatId, { enabled = true } = {}) {
  return useQuery({
    queryKey: chatAppArtifactsKey(chatId),
    queryFn: ({ signal }) => fetchChatAppArtifacts(chatId, { signal }),
    enabled: Boolean(enabled && chatId),
    staleTime: 0,
  })
}

async function fetchUninstalledApps({ signal } = {}) {
  const res = await api.apps.uninstalled({ signal })
  const data = await jsonOrThrow(res, 'uninstalled apps fetch failed:')
  return Array.isArray(data) ? data : []
}

function useUninstalledAppsQuery() {
  return useQuery({
    queryKey: uninstalledAppsKey,
    queryFn: fetchUninstalledApps,
    staleTime: 0,
    refetchOnMount: 'always',
  })
}

const appsKeyHash = hashKey(appsKey)

/** The apps list as the shell last reconciled it, read without becoming a
 *  fetcher. Any `useQuery` observer installs its own query function on the
 *  shared `['apps']` entry, so a later invalidation would skip the shell's
 *  reconciliation (confirmed deletions, cleared activity). Small read-only
 *  surfaces such as icons watch the cache instead; `undefined` until the
 *  shell's list arrives. */
function useCachedAppsList() {
  const queryClient = useQueryClient()
  const subscribe = useCallback(onChange => queryClient.getQueryCache().subscribe(
    event => { if (event.query.queryHash === appsKeyHash) onChange() },
  ), [queryClient])
  const read = useCallback(() => queryClient.getQueryData(appsKey), [queryClient])
  return useSyncExternalStore(subscribe, read, read)
}

function useAppsQuery({ reconcile, enabled = true, staleTime } = {}) {
  return useQuery({
    queryKey: appsKey,
    queryFn: async (context) => {
      const rows = await fetchApps(context)
      return reconcile ? reconcile(rows) : rows
    },
    enabled,
    ...(staleTime === undefined ? {} : { staleTime }),
  })
}

async function fetchProjects({ signal } = {}) {
  const res = await api.projects.list({ signal })
  const data = await jsonOrThrow(res, 'projects fetch failed:')
  return Array.isArray(data) ? data : []
}

function useProjectsQuery() {
  return useQuery({ queryKey: projectsKey, queryFn: fetchProjects })
}

async function fetchProjectTemplates() {
  const res = await api.projects.templates()
  const data = await jsonOrThrow(res, 'project templates fetch failed:')
  return Array.isArray(data) ? data : []
}

function useProjectTemplatesQuery() {
  return useQuery({ queryKey: projectTemplatesKey, queryFn: fetchProjectTemplates })
}

async function fetchChatCurrentUsage(
  chatId,
  provider,
  providerSessionId,
  { signal } = {},
) {
  const res = await api.chats.currentUsage(chatId, {
    provider,
    providerSessionId,
    signal,
  })
  return jsonOrThrow(res, 'current chat usage fetch failed:')
}

async function fetchChatUsage(chatId, { signal } = {}) {
  const res = await api.chats.usage(chatId, { signal })
  return jsonOrThrow(res, 'chat usage fetch failed:')
}

function useChatUsageQuery(chatId, { enabled = true } = {}) {
  return useQuery({
    queryKey: chatUsageKey(chatId),
    queryFn: context => fetchChatUsage(chatId, context),
    enabled: enabled && Boolean(chatId),
    staleTime: 60_000,
    retry: 0,
  })
}

async function fetchChatContextSizes(chatId, { signal } = {}) {
  const res = await api.chats.contextSizes(chatId, { signal })
  return jsonOrThrow(res, 'chat context sizes fetch failed:')
}

// Measured each time /context opens. A compaction can finish anywhere — this
// composer, a resumed or automatic run, another device — and only the first
// can invalidate this cache, so opening the panel always re-reads; the last
// answer shows meanwhile. A compaction while a panel is open invalidates it
// (ChatView's onCompacted).
function chatContextSizesQueryOptions(chatId, { enabled = true } = {}) {
  return {
    queryKey: chatContextSizesKey(chatId),
    queryFn: context => fetchChatContextSizes(chatId, context),
    enabled: enabled && Boolean(chatId),
    refetchOnMount: 'always',
    retry: 0,
  }
}

function useChatContextSizesQuery(chatId, options) {
  return useQuery(chatContextSizesQueryOptions(chatId, options))
}

function useChatCurrentUsageQuery(
  chatId,
  provider,
  providerSessionId,
  { enabled = true } = {},
) {
  return useQuery({
    queryKey: chatCurrentUsageKey(chatId, provider, providerSessionId),
    queryFn: context => fetchChatCurrentUsage(
      chatId,
      provider,
      providerSessionId,
      context,
    ),
    enabled: enabled && Boolean(chatId && provider && providerSessionId),
    staleTime: 60_000,
    retry: 0,
  })
}

async function fetchAppToken(appId) {
  const res = await api.auth.provider.appToken(appId)
  const data = await jsonOrThrow(res, 'app-token fetch failed:')
  return data.token
}

async function fetchAppConsent(appId) {
  const res = await api.apps.consent(appId)
  return jsonOrThrow(res, 'app consent fetch failed:')
}

// The recurring jobs installed apps declare.
function useAppSchedulesQuery() {
  return useQuery({
    queryKey: ['app-schedules'],
    queryFn: async () => jsonOrThrow(await api.apps.schedules(), 'app schedules fetch failed:'),
    staleTime: 60_000,
  })
}

// What the app asks for, or `accepted` / `not_applicable` when nothing is needed.
function useAppConsentQuery(appId) {
  return useQuery({
    queryKey: ['app-consent', appId],
    enabled: !!appId,
    queryFn: () => fetchAppConsent(appId),
    staleTime: 60_000,
  })
}

// Whether a new waiting payment reaches this page as a system event: the shell
// provides true, since its stream invalidates the waiting payments on
// `credits_charge_requested`, and reads them slowly anyway in case one was
// lost. Elsewhere (an app on its own page) they are polled faster while the
// app is on screen (see waitingPaymentsRefresh).
export const WaitingPaymentsPushedContext = createContext(false)

// The app's credits charges waiting for the owner's Pay or Cancel. `visible`
// is whether the app is on screen, where its Pay sheet can show.
function useAppWaitingPaymentsQuery(appId, { enabled = true, visible = true } = {}) {
  const pushed = useContext(WaitingPaymentsPushedContext)
  return useQuery({
    queryKey: ['app-credits-payments', appId],
    enabled: !!appId && enabled,
    queryFn: async () => jsonOrThrow(await api.apps.waitingPayments(appId), 'waiting payments fetch failed:'),
    ...waitingPaymentsRefresh({ pushed, visible }),
  })
}

// What the owner can spend, shown beside a price while its Pay sheet is up.
// Read afresh each time the sheet appears and on a return to the tab, where
// the owner may have just bought credits. Unreadable, the sheet asks without it.
function useCreditsBalanceQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: ['credits-balance'],
    enabled,
    queryFn: async () => jsonOrThrow(await api.apps.creditsBalance(), 'credits balance fetch failed:'),
    staleTime: 0,
    gcTime: 0,
    retry: false,
    refetchOnWindowFocus: true,
  })
}

function useAppTokenQuery(appId, { enabled = true } = {}) {
  return useQuery({
    queryKey: ['app-token', appId],
    enabled: !!appId && enabled,
    queryFn: () => fetchAppToken(appId),
    staleTime: 5 * 60_000,
    // Mounted canvases stay alive in the shell's LRU for many hours. Refresh
    // before the app-token's JWT expiry even while the canvas is hidden, then
    // AppCanvas forwards the new token into the existing frame without remounting.
    refetchInterval: (query) => appTokenRefreshInterval(query.state.data),
    refetchIntervalInBackground: true,
    // Belt: server tokens expire at 8h. Cap gc below that expiry so a
    // re-opened app that sat idle overnight fetches a fresh token rather
    // than serving a long-cached (possibly expired) one. 7 hours keeps
    // the latch semantics and the offline-fallback path unchanged — the
    // latch store is keyed by appId+version and is not affected by gcTime.
    gcTime: 7 * 60 * 60_000,
  })
}

async function fetchProvidersStatus() {
  const res = await api.auth.provider.statuses()
  return jsonOrThrow(res, 'provider statuses fetch failed:')
}

function useProvidersStatusQuery({ enabled = true, refetchOnMount } = {}) {
  return useQuery({
    queryKey: providersStatusKey,
    queryFn: fetchProvidersStatus,
    enabled,
    ...(refetchOnMount === undefined ? {} : { refetchOnMount }),
    // Cheap query whose data rarely changes within a session — refresh
    // credentials only flip after explicit re-auth or a change on disk. The
    // useProviderAuthStatus hook invalidates on visibilitychange so a
    // wake-from-background triggers exactly one refetch; everything in
    // between rides this 5-minute cache.
    staleTime: 5 * 60_000,
  })
}

function markProviderConnected(queryClient, providerId) {
  if (!providerId) return
  queryClient.setQueryData(providersStatusKey, current => ({
    ...(current || {}),
    [providerId]: {
      ...(current?.[providerId] || {}),
      configured: true,
    },
  }))
  // Authentication endpoints only return success after credentials are
  // durable. Publish that committed fact synchronously, then let the cheap
  // aggregate probe reconcile any additional provider metadata off-path.
  void queryClient.invalidateQueries({ queryKey: providersStatusKey })
}

async function fetchModelRegistry() {
  const res = await api.models.list()
  const data = await jsonOrThrow(res, 'model registry fetch failed:')
  return {
    providers: data?.providers || {},
    defaults: data?.defaults || {},
    replacements: data?.replacements || {},
  }
}

// These are three cheap, read-only attempts after the initial request. The
// picker otherwise turns one brief PWA/edge wobble into a sticky error that
// survives until the owner manually taps Retry. Keep the bound local to model
// reads rather than making every shell query more aggressive.
const MODEL_READ_RETRY_COUNT = 3

function modelRegistryQueryOptions({ enabled = true, ...options } = {}) {
  return {
    ...options,
    queryKey: modelRegistryKey,
    queryFn: fetchModelRegistry,
    enabled,
    // Mirror the server-side cache TTL so the client doesn't refetch
    // more often than upstream gives us new data. Refetches happen
    // through explicit invalidation (a provider or account change), not on
    // every popover open.
    staleTime: 5 * 60_000,
    retry: MODEL_READ_RETRY_COUNT,
  }
}

function invalidateModelRegistry(queryClient) {
  // Invalidation alone joins a pending first read. Its pre-change catalogue
  // would then count as fresh for the full picker TTL.
  const registry = { queryKey: modelRegistryKey }
  void queryClient.cancelQueries(registry)
  return queryClient.invalidateQueries(registry)
}

function useModelRegistryQuery(options) {
  return useQuery(modelRegistryQueryOptions(options))
}

async function fetchModelPrefs() {
  // The same bounded retry budget as registry reads, spent inside one fetch so
  // React Query does not multiply it. A read that still fails throws: React
  // Query then keeps the last-known preferences (restored from disk after a
  // reload) instead of replacing them, so a restart never makes the picker
  // forget the owner's choices. Readers decide what an unreadable,
  // never-loaded set means (see `modelPrefsView`).
  let lastError
  for (let attempt = 0; attempt <= MODEL_READ_RETRY_COUNT; attempt += 1) {
    try {
      const res = await api.owner.modelPrefs.get()
      const data = await jsonOrThrow(res, 'model prefs fetch failed:')
      return { hidden_ids: data?.hidden_ids || [], recent_ids: data?.recent_ids || [],
        selected_agent: data?.selected_agent || null }
    } catch (error) {
      lastError = error
    }
  }
  throw lastError
}

const SHOW_ALL_MODEL_PREFS = Object.freeze({ hidden_ids: [], recent_ids: [] })

/**
 * What a preferences reader shows. `prefs` is the last-known saved set, even
 * while the server is unreachable; only when none was ever read and the read
 * failed does it fall back to hiding nothing, so a chat picker still offers
 * every model. `unavailable` means the server could not confirm `prefs` just
 * now, so editors and confirmations never present it as the saved state.
 */
function modelPrefsView(prefsQuery) {
  const unavailable = prefsQuery.isError
  return {
    prefs: prefsQuery.data ?? (unavailable ? SHOW_ALL_MODEL_PREFS : undefined),
    unavailable,
  }
}

// An optimistic visibility edit is shown at once but is not yet saved. It
// carries the server-confirmed set it overlays under this field so a reload
// during a restart persists the confirmed choices, never the pending edit (see
// confirmedModelPrefs and queryClient.js). The field is NON-ENUMERABLE: readers
// and the public cache shape see only hidden_ids/recent_ids/selected_agent, so
// attaching it never changes what an editor or a cache comparison observes. It
// is dropped the instant the newest save confirms or a fresh read lands.
const CONFIRMED_PREFS_FIELD = '__confirmedPrefs'

/** Attach `confirmed` to a public prefs object without changing its enumerable
 * shape, so only persistence (via confirmedModelPrefs) reads it. */
function withConfirmedBase(prefs, confirmed) {
  return Object.defineProperty(prefs, CONFIRMED_PREFS_FIELD, {
    value: confirmed, enumerable: false, writable: true, configurable: true,
  })
}

/**
 * The server-confirmed preferences behind any pending optimistic visibility
 * edit: the overlaid base when one is pending, the plain saved set when none
 * is, or undefined when none was ever read. Persistence keeps only this, so a
 * reopened shell never turns a pending, unsaved edit into a saved choice.
 */
export function confirmedModelPrefs(data) {
  if (data && typeof data === 'object' && CONFIRMED_PREFS_FIELD in data) {
    return data[CONFIRMED_PREFS_FIELD]
  }
  return data
}

// Picker visibility saves from every editor reach the server one at a time,
// in the order they were made, so two quick taps on one switch never land out
// of order. Only the newest save may replace the cache with the server's list,
// so an earlier answer never briefly undoes a later change still shown
// optimistically. Each save is time-boxed so one stuck request cannot hold
// back every later save for the page's life. A save the browser gave up on
// may still reach the server after a later one, so once any save's outcome is
// unknown the newest save re-reads the list instead of trusting its answer.
const MODEL_PREFS_SAVE_TIMEOUT_MS = 15_000
let latestPrefsSave = Promise.resolve(null)
let prefsSaveOutcomeUnknown = false

async function sendModelPrefsChanges(changes) {
  try {
    const res = await api.owner.modelPrefs.update(changes, { timeoutMs: MODEL_PREFS_SAVE_TIMEOUT_MS })
    const saved = res.ok ? await res.json() : null
    return Array.isArray(saved?.hidden_ids) ? saved : null
  } catch {
    prefsSaveOutcomeUnknown = true
    return null
  }
}

/**
 * Shows `changes` (`{ id: hidden }`) at once and saves only them. Resolves
 * true when the server applied them. After the newest save settles the cache
 * holds the server's list: its answer, or a fresh read after a failure or
 * after any save timed out.
 */
async function saveModelPrefsChanges(queryClient, changes) {
  // A read already in flight would land the list from before this change.
  await queryClient.cancelQueries({ queryKey: modelPrefsKey })
  queryClient.setQueryData(modelPrefsKey, (prev) => {
    const hidden = new Set(prev?.hidden_ids || [])
    for (const [id, hide] of Object.entries(changes)) {
      if (hide) hidden.add(id)
      else hidden.delete(id)
    }
    // Keep the confirmed set this edit overlays so a reload cannot persist the
    // pending edit as saved; a stacked edit reuses the one true confirmed base.
    return withConfirmedBase({ ...prev, hidden_ids: [...hidden] }, confirmedModelPrefs(prev))
  })
  const optimisticPrefs = queryClient.getQueryData(modelPrefsKey)
  const save = latestPrefsSave.then(() => sendModelPrefsChanges(changes))
  latestPrefsSave = save
  const saved = await save
  if (saved) queryClient.setQueryData(modelPrefsKey, previous => {
    if (latestPrefsSave === save) {
      // The newest save: its acknowledged list is both the confirmed state and
      // what shows now, so drop the overlay and persist a plain saved set.
      const { [CONFIRMED_PREFS_FIELD]: _confirmedBase, ...base } = previous || {}
      return {
        ...base,
        hidden_ids: saved.hidden_ids,
        // The server response includes concurrent sends committed before this
        // visibility save. Keep a newer cache refresh only when one actually
        // landed after our optimistic write.
        recent_ids: previous === optimisticPrefs
          ? (saved.recent_ids ?? [])
          : (base.recent_ids ?? saved.recent_ids ?? []),
      }
    }
    // A superseded save whose serialized response the server still acknowledged:
    // advance the confirmed base to its list so a reload cannot lose it, while
    // keeping the newer optimistic choice on screen.
    const prevBase = confirmedModelPrefs(previous)
    return withConfirmedBase({ ...previous }, {
      ...prevBase,
      hidden_ids: saved.hidden_ids,
      recent_ids: saved.recent_ids ?? prevBase?.recent_ids ?? [],
    })
  })
  if (latestPrefsSave === save) {
    if (!saved || prefsSaveOutcomeUnknown) void queryClient.invalidateQueries({ queryKey: modelPrefsKey })
    prefsSaveOutcomeUnknown = false
  }
  return Boolean(saved)
}

function modelPrefsQueryOptions({ enabled = true, ...options } = {}) {
  return {
    ...options,
    queryKey: modelPrefsKey,
    queryFn: fetchModelPrefs,
    // A newly opened job picker must confirm the latest saved agent, not a
    // still-fresh snapshot from before a chat model or effort change.
    staleTime: 0,
    enabled,
    retry: false,
  }
}

/**
 * Register the model-prefs query defaults on a client at its ownership, before
 * any query is hydrated from disk or an observer mounts. An optimistic edit
 * records the confirmed set it overlays on a non-enumerable field (see
 * withConfirmedBase); structural sharing would rebuild the cached object from
 * its enumerable keys alone and drop that field, so a save against a
 * seeded/rehydrated cache would persist the pending edit instead of the
 * confirmed baseline. Disabling it as a query default (not just in the observer
 * options) makes the query carry the setting from the moment it is built.
 * Production registers this on the shared client; tests that save must mirror
 * it on their own client.
 */
export function applyModelPrefsQueryDefaults(queryClient) {
  queryClient.setQueryDefaults(modelPrefsKey, { structuralSharing: false })
}

function useModelPrefsQuery(options) {
  return useQuery(modelPrefsQueryOptions(options))
}

async function fetchWalkthrough() {
  const res = await api.owner.walkthrough.get()
  const data = await jsonOrThrow(res, 'walkthrough status fetch failed:')
  // localStorage fallback: the WalkthroughOverlay writes this key on
  // dismiss alongside the optimistic-cache update, so even when the
  // POST to /owner/walkthrough/complete fails (flaky connection, tab
  // closed before persist) the next session still considers the user
  // onboarded. Server takes precedence — completed=true from either
  // side wins.
  let localCompleted = false
  try { localCompleted = localStorage.getItem('mobius:walkthrough-completed') === '1' } catch (_) {}
  const completed = !!data?.completed || localCompleted
  // Reconcile: if local says completed but server doesn't, fire a
  // background POST to land the persist that didn't make it last
  // time. Without this the localStorage write would be a one-way door
  // — Owner.walkthrough_completed_at would stay NULL forever, breaking
  // downstream onboarding analytics. Fire-and-forget; the next fetch
  // sees the updated server state OR the local flag still holds.
  if (localCompleted && !data?.completed) {
    api.owner.walkthrough.complete().catch(() => {})
  }
  return {
    completed,
    completed_at: data?.completed_at || null,
  }
}

function useWalkthroughQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: walkthroughKey,
    queryFn: fetchWalkthrough,
    enabled,
    // Walkthrough state never reverts (completion is monotonic), so
    // once we get a `completed: true` there's no point refetching.
    // The 24h staleTime is just a safety net for the rare case where
    // a sibling tab marks completion while this tab is open.
    staleTime: 24 * 60 * 60_000,
  })
}

async function fetchVersion() {
  const res = await api.version()
  return jsonOrThrow(res, 'version fetch failed:')
}

function useVersionQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: versionKey,
    queryFn: fetchVersion,
    enabled,
    // staleTime 0 so the "Check for updates" path always re-reads the live
    // build identity rather than a stale cached value.
    staleTime: 0,
  })
}

async function fetchPlatformStatus() {
  const res = await api.platform.status()
  return jsonOrThrow(res, 'platform status fetch failed:')
}

function usePlatformStatusQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: platformStatusKey,
    queryFn: fetchPlatformStatus,
    enabled,
    // Settings paints the persisted last-known release immediately. Its owner
    // then refreshes on every activation so the cache never suppresses a live
    // update check.
    staleTime: 0,
  })
}

export const versionQueries = {
  current: {
    useQuery: useVersionQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: versionKey }),
  },
}

async function fetchPlatformAutoUpdate() {
  const res = await api.platform.autoUpdate()
  return jsonOrThrow(res, 'automatic update schedule fetch failed:')
}

function usePlatformAutoUpdateQuery({ enabled = true, ...refresh } = {}) {
  // Persisted like the status above: the row paints its last-known schedule
  // at once and refreshes on every Settings visit. ``refresh`` lets the
  // sidebar's dot add its own re-check rules to the same cached read.
  return useQuery({ queryKey: platformAutoUpdateKey, queryFn: fetchPlatformAutoUpdate, enabled, staleTime: 0, ...refresh })
}

// The saved record changed, or may have while the stream was down. A first read
// still out has no data yet, so an invalidation would join it and keep its older
// answer: cancel it first.
async function refreshPlatformAutoUpdate(queryClient) {
  await queryClient.cancelQueries({ queryKey: platformAutoUpdateKey, exact: true })
  return queryClient.invalidateQueries({ queryKey: platformAutoUpdateKey, exact: true })
}

export const platformAutoUpdateQueries = {
  current: {
    key: platformAutoUpdateKey,
    useQuery: usePlatformAutoUpdateQuery,
    refresh: refreshPlatformAutoUpdate,
  },
}

async function fetchPlatformEditMode() {
  const res = await api.platform.editMode()
  return jsonOrThrow(res, 'edit mode fetch failed:')
}

function usePlatformEditModeQuery({ enabled = true } = {}) {
  // Read on every Settings visit: Turn on in a chat changes it too.
  return useQuery({ queryKey: platformEditModeKey, queryFn: fetchPlatformEditMode, enabled, staleTime: 0 })
}

export const platformEditModeQueries = {
  current: { key: platformEditModeKey, useQuery: usePlatformEditModeQuery },
}

async function fetchPlatformVersion() {
  const res = await api.platform.version()
  return jsonOrThrow(res, 'platform version fetch failed:')
}

function usePlatformVersionQuery({ enabled = true } = {}) {
  // Persisted like the schedule: the Version rows paint their last answer at
  // once and refresh on every Settings visit.
  return useQuery({ queryKey: platformVersionKey, queryFn: fetchPlatformVersion, enabled, staleTime: 0 })
}

// Reads the view now and resolves to it, or throws when it could not be read.
// A read already under way may have started before what the caller knows
// changed, so it is cancelled rather than joined.
async function readPlatformVersion(queryClient) {
  await queryClient.cancelQueries({ queryKey: platformVersionKey })
  return queryClient.fetchQuery({ queryKey: platformVersionKey, queryFn: fetchPlatformVersion, staleTime: 0 })
}

// A saved channel shows at once. What depends on it (the version, how far
// behind, the local changes) is marked stale until it is read again, so a
// failed read leaves the saved choice on screen rather than the old one.
// Resolves to whether the new details were read.
async function platformChannelSaved(queryClient, channel) {
  await queryClient.cancelQueries({ queryKey: platformVersionKey })
  queryClient.setQueryData(platformVersionKey, view => view && { ...view, channel, details_stale: true })
  try {
    await readPlatformVersion(queryClient)
    return true
  } catch {
    return false
  }
}

// An owner's update check reads the local changes again even when no release
// moved: they change with the files, not with the releases. A read already
// under way is joined rather than restarted.
function platformVersionChecked(queryClient) {
  return queryClient.invalidateQueries({ queryKey: platformVersionKey }, { cancelRefetch: false })
}

export const platformVersionQueries = {
  current: { key: platformVersionKey, useQuery: usePlatformVersionQuery, read: readPlatformVersion },
  channelSaved: platformChannelSaved,
  checked: platformVersionChecked,
}

export const platformStatusQueries = {
  current: {
    key: platformStatusKey,
    useQuery: usePlatformStatusQuery,
  },
}

export const themeQueries = {
  keys: {
    all: themeKey,
    mode: themeModeKey,
  },
  fetch: fetchTheme,
  useQuery: useThemeQuery,
  invalidate: (queryClient, options = {}) => queryClient.invalidateQueries({ queryKey: themeKey, ...options }),
  mode: {
    invalidate: (queryClient, options = {}) => queryClient.invalidateQueries({ queryKey: themeModeKey, ...options }),
  },
}

export const setupQueries = {
  status: {
    useQuery: useSetupStatusQuery,
  },
}

export const settingsQueries = {
  owner: {
    key: settingsKey,
    useQuery: useSettingsQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: settingsKey }),
  },
  providerUsage: {
    keyFor: providerUsageKey,
    useQuery: useProviderUsageQuery,
    refresh: (queryClient, provider) => {
      usageRefreshes.add(provider)
      return queryClient.refetchQueries({ queryKey: providerUsageKey(provider) })
    },
    reset: (queryClient, provider) => queryClient.resetQueries({
      queryKey: provider ? providerUsageKey(provider) : providerUsageRootKey,
    }),
    invalidate: (queryClient, provider) => queryClient.invalidateQueries({
      queryKey: provider ? providerUsageKey(provider) : providerUsageRootKey,
    }),
  },
}

export const appQueries = {
  keys: {
    all: appsKey,
    token: (appId) => ['app-token', appId],
  },
  consent: {
    key: (appId) => ['app-consent', appId],
    useQuery: useAppConsentQuery,
    invalidate: (queryClient, appId) => queryClient.invalidateQueries({ queryKey: ['app-consent', appId] }),
    // Accepting or revoking an app's access (or an update that asks again)
    // also decides whether its project types are offered in New project.
    changed: (queryClient, appId) => Promise.all([
      queryClient.invalidateQueries({ queryKey: ['app-consent', appId] }),
      queryClient.invalidateQueries({ queryKey: projectTemplatesKey }),
    ]),
  },
  schedules: { useQuery: useAppSchedulesQuery },
  creditsBalance: { useQuery: useCreditsBalanceQuery },
  creditsPayments: {
    useQuery: useAppWaitingPaymentsQuery,
    invalidate: (queryClient, appId) => queryClient.invalidateQueries({
      predicate: q => q.queryKey[0] === 'app-credits-payments' && String(q.queryKey[1]) === String(appId),
    }),
    // An answered payment leaves the list before it is read again.
    remove: (queryClient, appId, paymentId) => queryClient.setQueriesData({
      predicate: q => q.queryKey[0] === 'app-credits-payments' && String(q.queryKey[1]) === String(appId),
    }, data => withoutPayment(data, paymentId)),
  },
  uninstalled: {
    key: uninstalledAppsKey,
    useQuery: useUninstalledAppsQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: uninstalledAppsKey }),
  },
  list: {
    key: appsKey,
    fetch: fetchApps,
    useQuery: useAppsQuery,
    useCached: useCachedAppsList,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: appsKey }),
  },
  token: {
    key: (appId) => ['app-token', appId],
    fetch: fetchAppToken,
    useQuery: useAppTokenQuery,
    invalidate: (queryClient, appId) => queryClient.invalidateQueries({ queryKey: ['app-token', appId] }),
  },
}

export const chatAppArtifactQueries = {
  keys: {
    detail: chatAppArtifactsKey,
  },
  detail: {
    useQuery: useChatAppArtifactsQuery,
    invalidate: (queryClient, chatId) => queryClient.invalidateQueries({
      queryKey: chatAppArtifactsKey(chatId),
    }),
  },
  invalidateAll: queryClient => queryClient.invalidateQueries({
    queryKey: chatAppArtifactsRootKey,
  }),
}

export const appSourceQueries = {
  keys: {
    root: (appId) => ['app-source', String(appId)],
    files: (appId, path = '') => ['app-source', String(appId), 'files', path],
    gitStatus: (appId) => ['app-source', String(appId), 'git', 'status'],
    gitDiff: (appId, path) => ['app-source', String(appId), 'git', 'diff', path],
  },
  invalidate: (queryClient, appId) => queryClient.invalidateQueries({
    queryKey: appId == null ? ['app-source'] : ['app-source', String(appId)],
  }),
}

export const projectQueries = {
  keys: {
    all: projectsKey,
    importSources: ['projects', 'import-sources'],
    detail: (projectId) => ['projects', 'detail', projectId],
    chats: (projectId) => ['projects', 'chats', projectId],
    fileIndex: (projectId) => ['projects', 'file-index', projectId],
    artifacts: (projectId) => ['projects', 'artifacts', projectId],
    workClaims: (projectId) => ['projects', 'work-claims', String(projectId)],
  },
  list: {
    fetch: fetchProjects,
    useQuery: useProjectsQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: projectsKey }),
  },
  importSources: {
    useQuery: (enabled = false) => useQuery({
      queryKey: ['projects', 'import-sources'],
      queryFn: async () => readJson(await api.projects.importSources(), 'Existing work failed:'),
      enabled,
      staleTime: 0,
    }),
    invalidate: queryClient => queryClient.invalidateQueries({ queryKey: ['projects', 'import-sources'] }),
  },
  templates: {
    key: projectTemplatesKey,
    useQuery: useProjectTemplatesQuery,
  },
  files: {
    invalidate: (queryClient, projectId) => queryClient.invalidateQueries({
      queryKey: ['projects', 'files', projectId],
    }),
  },
  artifacts: {
    invalidate: (queryClient, projectId) => queryClient.invalidateQueries({
      queryKey: ['projects', 'artifacts', projectId],
    }),
  },
}

export const chatQueries = {
  keys: {
    all: chatsKey,
    messages: (chatId) => ['chat-messages', chatId],
    currentUsage: chatCurrentUsageKey,
    contextSizes: chatContextSizesKey,
  },
  list: {
    key: chatsKey,
    // A bounded read: hooks/chatListQuery.js owns paging and its merge.
    fetch: fetchChatList,
    reads: chatListReads,
    useQuery: useChatListQuery,
    usePaging: useChatListPaging,
    useRowsPresent: useChatRowsPresent,
    loadMore: loadMoreChatList,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: chatsKey }),
  },
  messages: {
    remove: (queryClient, chatId) => queryClient.removeQueries({ queryKey: ['chat-messages', chatId] }),
  },
  usage: {
    useQuery: useChatUsageQuery,
    invalidate: (queryClient, chatId) => queryClient.invalidateQueries({
      queryKey: chatId ? chatUsageKey(chatId) : chatUsageRootKey,
    }),
  },
  contextSizes: {
    options: chatContextSizesQueryOptions,
    useQuery: useChatContextSizesQuery,
  },
  currentUsage: {
    useQuery: useChatCurrentUsageQuery,
    invalidate: (queryClient, chatId) => queryClient.invalidateQueries({
      queryKey: chatId
        ? [...chatCurrentUsageRootKey, chatId]
        : chatCurrentUsageRootKey,
    }),
  },
}


export const authQueries = {
  provider: {
    statuses: {
      key: providersStatusKey,
      fetch: fetchProvidersStatus,
      useQuery: useProvidersStatusQuery,
      invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: providersStatusKey }),
      refresh: (queryClient) => queryClient.fetchQuery({
        queryKey: providersStatusKey,
        queryFn: fetchProvidersStatus,
        staleTime: 0,
      }),
      markConnected: markProviderConnected,
    },
  },
}

export const modelQueries = {
  keys: {
    registry: modelRegistryKey,
    prefs: modelPrefsKey,
  },
  registry: {
    key: modelRegistryKey,
    options: modelRegistryQueryOptions,
    useQuery: useModelRegistryQuery,
    invalidate: invalidateModelRegistry,
  },
  prefs: {
    key: modelPrefsKey,
    options: modelPrefsQueryOptions,
    useQuery: useModelPrefsQuery,
    view: modelPrefsView,
    saveChanges: saveModelPrefsChanges,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: modelPrefsKey }),
  },
  // A model connection was signed in or out, or switched on or off. Owner
  // settings reload too: they list background rows only for selectable
  // providers, so a stale draft would save a placeholder over the owner's row.
  // A reconnect may select a different account, so that provider's allowance
  // is cleared rather than shown while the new reading is in flight. Without a
  // provider only an app's model list changed, and every allowance stays.
  providersChanged: (queryClient, provider) => Promise.all([
    invalidateModelRegistry(queryClient),
    authQueries.provider.statuses.invalidate(queryClient),
    queryClient.invalidateQueries({ queryKey: settingsKey, exact: true }),
    provider && settingsQueries.providerUsage.reset(queryClient, provider),
  ]),
}

export const ownerQueries = {
  walkthrough: {
    key: walkthroughKey,
    useQuery: useWalkthroughQuery,
  },
}

// ── Notifications (bell badge + lightweight preview) ─────────────────────────
// No polling anywhere: the `notification_created` system-SSE event invalidates
// the unread count (Shell.handleSystemEvent), and the SSE reconnect hook
// reconciles anything missed while disconnected — the same posture as apps.
const notificationsListKey = ['notifications', 'history']
const notificationsUnreadKey = ['notifications', 'unread-count']
const notificationsNewKey = ['notifications', 'new-count']
const approvalsKey = ['notifications', 'approvals']
const NOTIFICATIONS_PREVIEW_SIZE = 8

async function fetchNotificationsPage({ pageParam = null } = {}) {
  const res = await api.notifications.list({
    limit: NOTIFICATIONS_PREVIEW_SIZE,
    before: pageParam?.id,
    beforeAt: pageParam?.sentAt,
  })
  const data = await jsonOrThrow(res, 'notifications fetch failed:')
  return Array.isArray(data) ? data : []
}

const notificationHistoryOptions = {
  queryKey: notificationsListKey,
  queryFn: fetchNotificationsPage,
  initialPageParam: null,
  getNextPageParam: page => (
    page.length === NOTIFICATIONS_PREVIEW_SIZE
      ? { id: page.at(-1).id, sentAt: page.at(-1).sent_at }
      : undefined
  ),
}

function useNotificationsListQuery({ enabled = true } = {}) {
  return useInfiniteQuery({ ...notificationHistoryOptions, enabled })
}

async function fetchUnreadCount() {
  const res = await api.notifications.unreadCount()
  const data = await jsonOrThrow(res, 'unread count fetch failed:')
  return typeof data?.count === 'number' ? data.count : 0
}

function useUnreadCountQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: notificationsUnreadKey,
    queryFn: fetchUnreadCount,
    enabled,
    staleTime: 60_000,
  })
}

async function fetchNewCount() {
  const res = await api.notifications.newCount()
  const data = await jsonOrThrow(res, 'new count fetch failed:')
  return typeof data?.count === 'number' ? data.count : 0
}

function useNewCountQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: notificationsNewKey,
    queryFn: fetchNewCount,
    enabled,
    staleTime: 60_000,
  })
}

async function fetchOpenApprovals() {
  const res = await api.chats.openApprovals()
  // A shared-browser guest has no list of the owner's approvals.
  if (res.status === 403) return []
  const data = await jsonOrThrow(res, 'approvals fetch failed:')
  return Array.isArray(data) ? data : []
}

function useOpenApprovalsQuery() {
  return useQuery({ queryKey: approvalsKey, queryFn: fetchOpenApprovals, staleTime: 0 })
}

export const notificationQueries = {
  list: {
    key: notificationsListKey,
    options: notificationHistoryOptions,
    useQuery: useNotificationsListQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: notificationsListKey }),
  },
  unreadCount: {
    key: notificationsUnreadKey,
    useQuery: useUnreadCountQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: notificationsUnreadKey }),
  },
  newCount: {
    key: notificationsNewKey,
    useQuery: useNewCountQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: notificationsNewKey }),
  },
  // The chats with approvals open: `[{ chat_id, title, requests }]` (ApprovalsScreen).
  approvals: {
    key: approvalsKey,
    useQuery: useOpenApprovalsQuery,
    invalidate: (queryClient) => queryClient.invalidateQueries({ queryKey: approvalsKey }),
  },
}

// Convenience re-export used by ChatView's setQueryData calls.
export const chatMessagesQueryKey = chatQueries.keys.messages
