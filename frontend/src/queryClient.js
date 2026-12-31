/**
 * TanStack Query setup with IndexedDB persistence.
 *
 * The QueryClient is the canonical client cache for everything fetched
 * from the server (theme, chats, messages, apps, owner). Components
 * subscribe via useQuery hooks and re-render automatically when the
 * cache for their query key changes — no manual fetch+useState in
 * consumers, no per-component loading flash on mount.
 *
 * Persistence (`createAsyncStoragePersister` + `lib/queryCacheStore.js`) mirrors
 * the in-memory cache to IndexedDB using IndexedDB's native structured clone,
 * writing only the queries that changed.
 * After a reload, queries hydrate from disk before any network round-trip —
 * chats and messages appear instantly, then revalidate in background.
 *
 * `defaultOptions` are tuned to "cached but not stale": staleTime 30s
 * means data is considered fresh for 30s (no refetch on remount in
 * that window), while gcTime 24h bounds inactive queries during a live
 * session. The last persisted snapshot itself does not expire by age: it is
 * the shell's durable offline fallback and is explicitly erased on logout.
 * Background saves keep only the most recently used chats' history and wait
 * for the cache and the owner's input to settle and the main thread to idle
 * (waitForQuietIdle).
 * Tweak per-query via the queryKey/queryFn config.
 */
import { QueryClient, dehydrate } from '@tanstack/react-query'
import { createAsyncStoragePersister } from '@tanstack/query-async-storage-persister'
import { compactPersistedChatDetailCacheValue } from './lib/chatDetailCache.js'
import { clearSavedQueryCache, readSavedQueryCache, writeSavedQueryCache } from './lib/queryCacheStore.js'
import { applyModelPrefsQueryDefaults, confirmedModelPrefs } from './hooks/queries.js'

const QUERY_CACHE_BUSTER = 'v1'
export const QUERY_CACHE_RELOAD_FLUSH_TIMEOUT_MS = 750

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      gcTime: 24 * 60 * 60 * 1000,
      refetchOnWindowFocus: false,
      refetchOnReconnect: true,
      retry: 1,
    },
  },
})

// Before any query is hydrated from disk or observed, so an optimistic model-
// prefs edit's confirmed baseline survives a save against a seeded cache.
applyModelPrefsQueryDefaults(queryClient)

// A background save holds the snapshot taken when it started, then waits for
// quiet. A reload hand-off flush written meanwhile is newer, so that save is
// dropped rather than overwriting it while the old page is still navigating.
let reloadFlushes = 0

const backgroundSaveStorage = {
  getItem: readSavedQueryCache,
  removeItem: clearSavedQueryCache,
  setItem: async (_key, value) => {
    const flushesBefore = reloadFlushes
    await waitForQuietIdle()
    if (reloadFlushes !== flushesBefore) return undefined
    return writeSavedQueryCache(value)
  },
}

// Chats whose recent history the background save keeps for a cold or offline
// start. Every boot waits for the persisted cache to be read back, so a day of
// browsing must not grow it without bound. Older chats still list and load from the server.
export const PERSISTED_CHAT_DETAIL_LIMIT = 24

const MODEL_PREFS_PERSIST_KEY = JSON.stringify(['owner', 'model-prefs'])

/** Model preferences persist only their server-confirmed set, so a pending,
 * unsaved visibility edit never reopens as a saved choice. The in-cache
 * overlay marker (confirmedModelPrefs) must never reach disk on ANY write
 * path, so both the throttled save and the explicit reload handoff apply this.
 * A genuinely errored or confirmed entry is left as it is. */
function confirmedModelPrefsEntry(query) {
  if (JSON.stringify(query?.queryKey) !== MODEL_PREFS_PERSIST_KEY) return query
  return { ...query, state: { ...query.state, data: confirmedModelPrefs(query.state?.data) } }
}

/** Map every persisted query through `mapEntry`, leaving the rest of the
 * persisted client untouched. */
function mapPersistedQueries(persistedClient, mapEntry) {
  const queries = persistedClient?.clientState?.queries
  if (!Array.isArray(queries)) return persistedClient
  return {
    ...persistedClient,
    clientState: { ...persistedClient.clientState, queries: queries.map(mapEntry) },
  }
}

/** Normalise one cache entry before the throttled save writes it to IndexedDB,
 * without touching the live query cache. Chat transcripts are compacted to
 * bound steady-state growth; model preferences keep only their confirmed set. */
function persistedCacheEntry(query) {
  if (query?.queryKey?.[0] === 'chat-messages') {
    return {
      ...query,
      state: { ...query.state, data: compactPersistedChatDetailCacheValue(query.state?.data) },
    }
  }
  return confirmedModelPrefsEntry(query)
}

// Account photos are a few kilobytes. Every start waits for the saved cache to
// be read, so an unusually large one is shown but not saved.
const SAVED_IMAGE_MAX_BYTES = 256 * 1024

/** Keep an account photo only while the account data saved beside it names it,
 * so a sign-out, a disconnect or a new photo also removes the old one from
 * disk. Both save paths apply this. */
export function keepNamedImages(persistedClient) {
  const queries = persistedClient?.clientState?.queries
  if (!Array.isArray(queries)) return persistedClient
  const saved = head => queries.find(query => query?.queryKey?.[0] === head)?.state?.data
  const named = new Set([saved('identity-summary')?.avatar, saved('github')?.login])
  return {
    ...persistedClient,
    clientState: {
      ...persistedClient.clientState,
      queries: queries.filter(({ queryKey, state } = {}) => queryKey?.[0] !== 'authed-image'
        || (named.has(queryKey[2]) && state?.data?.bytes.byteLength <= SAVED_IMAGE_MAX_BYTES)),
    },
  }
}

/** Bound steady-state IndexedDB growth without changing the live query cache:
 * the most recently updated chats keep their last page of history, older
 * chats' history is left out, and every kept entry is normalised as above.
 * An explicit shell reload writes the full current window separately below. */
export function compactPersistedChatDetails(persistedClient) {
  const queries = persistedClient?.clientState?.queries
  if (!Array.isArray(queries)) return persistedClient
  const keptChats = new Set(queries
    .filter(query => query?.queryKey?.[0] === 'chat-messages')
    .sort((a, b) => (b.state?.dataUpdatedAt || 0) - (a.state?.dataUpdatedAt || 0))
    .slice(0, PERSISTED_CHAT_DETAIL_LIMIT))
  return {
    ...persistedClient,
    clientState: {
      ...persistedClient.clientState,
      queries: queries.flatMap(query => {
        if (query?.queryKey?.[0] === 'chat-messages' && !keptChats.has(query)) return []
        return [persistedCacheEntry(query)]
      }),
    },
  }
}

const SAVE_QUIET_MS = 400
const SAVE_MAX_DEFER_MS = 5_000
let lastBusyAt = 0
const noteBusy = () => { lastBusyAt = Date.now() }
// The idle gaps between the frames of a scroll, or of what a tap or a key
// started, are far shorter than a save.
for (const type of ['pointerdown', 'keydown', 'scroll']) {
  globalThis.document?.addEventListener(type, noteBusy, { capture: true, passive: true })
}

/**
 * Resolve when the cache and the owner's input have been still for `quietMs`
 * (or `maxDeferMs` has passed) and the main thread is idle. A streaming reply
 * changes the cache on every token; writing then would structured-clone its
 * transcript once a second in the middle of rendering. Waiting here also spaces
 * the throttled saves out for the rest of the turn, because the persister never
 * starts a save while one is still waiting.
 */
export async function waitForQuietIdle({
  quietMs = SAVE_QUIET_MS,
  maxDeferMs = SAVE_MAX_DEFER_MS,
  now = Date.now,
  lastChangeAt = () => lastBusyAt,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)),
  requestIdle = globalThis.requestIdleCallback,
} = {}) {
  const deadline = now() + maxDeferMs
  for (;;) {
    const quietFor = now() - lastChangeAt()
    if (quietFor < quietMs && now() < deadline) {
      await sleep(Math.min(quietMs - quietFor, deadline - now()))
      continue
    }
    if (typeof requestIdle !== 'function') return
    await new Promise(resolve => requestIdle(resolve, { timeout: 1_000 }))
    // Something may have started while waiting for the idle period.
    if (now() - lastChangeAt() >= quietMs || now() >= deadline) return
  }
}

// Earlier releases stored this value as one large JSON string. Keep restore
// compatible with that on-disk shape while writing the structured value
// directly from now on. Avoiding JSON.stringify on the main thread matters on
// large chat histories: the throttled save can otherwise land between touch
// start and the browser's first native scroll frame.
export function restorePersistedClient(storedClient) {
  return typeof storedClient === 'string'
    ? JSON.parse(storedClient)
    : storedClient
}

const throttledPersister = createAsyncStoragePersister({
  storage: backgroundSaveStorage,
  throttleTime: 1000,
  serialize: persistedClient => compactPersistedChatDetails(keepNamedImages(persistedClient)),
  deserialize: restorePersistedClient,
})

export const queryPersister = {
  ...throttledPersister,
  // Called for every cache change; the save itself stays throttled.
  persistClient: (persistedClient) => {
    noteBusy()
    return throttledPersister.persistClient(persistedClient)
  },
}

export const persistOptions = {
  persister: queryPersister,
  // Last-known owner state is more useful than a blank shell after a long
  // offline stretch. Every restored query revalidates normally when the server
  // returns, and logout explicitly deletes this owner-scoped database.
  maxAge: Infinity,
  buster: QUERY_CACHE_BUSTER,
  dehydrateOptions: { shouldDehydrateQuery: shouldPersistQuery },
}

// Decide whether a query's cache entry is mirrored to IndexedDB.
//
// Top-level domains (chats, chats shared with the owner, messages, theme, apps,
// app-consent) match on the first key segment. Settings persists what its overview paints, so it opens
// from disk with every row filled while the live reads revalidate:
//   - ['settings']                          → provider config + CLI versions
//   - ['settings','provider-usage',<id>]    → each provider's usage snapshot
//   - ['settings','row',<name>]             → a row's counts or state (useSavedRow.js)
//   - ['auth','providers','status']         → canonical provider state
//   - ['platform','status']                 → last-known release identity
//   - ['platform','auto-update']            → the automatic update schedule
//   - ['platform','version']                → release channel and local change counts
//   - ['github','status']                   → GitHub login and scope flags
//   - ['identity-summary']                  → Möbius handle, avatar fingerprint, mode
//   - ['authed-image',<path>,<key>]         → those two accounts' photos (keepNamedImages)
// The model picker persists what it needs to offer the owner's own choices
// while the server restarts or after a cold offline open:
//   - ['models', 'registry']                → the model catalogue
//   - ['owner', 'model-prefs']              → hidden/recent models, saved agent
// Everything else under ['auth'] and ['identity'] stays in memory: the
// setup-status gate is short-lived, and the full Möbius identity carries the
// private email, the avatar address and the account's deployments. A shared-browser guest uses
// its own memory-only client (App.jsx), so it never reads or writes this cache.
const PERSISTED_HEADS = new Set(['chats', 'chat-invites', 'chat-messages', 'theme', 'apps', 'app-consent', 'authed-image'])
const PERSISTED_FULL_KEYS = new Set([
  JSON.stringify(['settings']),
  JSON.stringify(['auth', 'providers', 'status']),
  JSON.stringify(['platform', 'status']),
  JSON.stringify(['platform', 'auto-update']),
  JSON.stringify(['platform', 'version']),
  JSON.stringify(['github', 'status']),
  JSON.stringify(['identity-summary']),
  JSON.stringify(['models', 'registry']),
  JSON.stringify(['owner', 'model-prefs']),
])

export function shouldPersistQueryKey(queryKey) {
  if (PERSISTED_HEADS.has(queryKey[0])) return true
  if (queryKey[0] === 'settings' && ['provider-usage', 'row'].includes(queryKey[1])) return true
  return PERSISTED_FULL_KEYS.has(JSON.stringify(queryKey))
}

/** Which cache entries both saves (the throttled one and the reload handoff)
 * write. A query still on its first fetch has nothing to keep, and TanStack
 * dehydrates it with its in-flight Promise, which IndexedDB cannot clone: one
 * such entry would fail the whole write and save nothing. */
export function shouldPersistQuery(query) {
  return query.state.status !== 'pending' && shouldPersistQueryKey(query.queryKey)
}

/** Force the current in-memory cache to IndexedDB before an intentional shell
 * reload. Normal persistence is deliberately throttled because live streams
 * update the chat cache frequently. A deferred shell rebuild can become idle
 * in the sub-second interval after terminal promotion, however; reloading in
 * that window used to hydrate the previous partial and make the final response
 * disappear until the chat remounted/refetched. This explicit terminal
 * handoff snapshots the same allowlisted cache without changing steady-state
 * throttling. */
export async function flushPersistedQueryCache(client = queryClient) {
  reloadFlushes += 1
  // Preserve the complete loaded chat window (no transcript compaction) but
  // still keep an unsaved preference edit from being written as the owner's
  // confirmed choice, exactly as the throttled save does.
  const persistedClient = mapPersistedQueries(keepNamedImages({
    buster: QUERY_CACHE_BUSTER,
    timestamp: Date.now(),
    clientState: dehydrate(client, persistOptions.dehydrateOptions),
  }), confirmedModelPrefsEntry)
  await writeSavedQueryCache(persistedClient)
}

/** Wait briefly for the reload handoff, but never let a blocked IndexedDB
 * transaction strand a waiting service-worker generation. The write itself is
 * still allowed to finish; this only bounds how long shell activation waits. */
export function awaitCacheFlushBeforeReload(
  flushPromise,
  {
    timeoutMs = QUERY_CACHE_RELOAD_FLUSH_TIMEOUT_MS,
    setTimeoutFn = (typeof setTimeout !== 'undefined' ? setTimeout : null),
    clearTimeoutFn = (typeof clearTimeout !== 'undefined' ? clearTimeout : null),
  } = {},
) {
  if (!setTimeoutFn || !Number.isFinite(timeoutMs) || timeoutMs < 0) {
    return Promise.resolve(flushPromise).catch(() => {})
  }
  return new Promise(resolve => {
    let settled = false
    let timer = null
    const finish = () => {
      if (settled) return
      settled = true
      if (timer != null && clearTimeoutFn) clearTimeoutFn(timer)
      resolve()
    }
    timer = setTimeoutFn(finish, timeoutMs)
    Promise.resolve(flushPromise).then(finish, finish)
  })
}
