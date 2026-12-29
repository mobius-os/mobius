/* The persisted query cache in IndexedDB: one record per query, plus an index
 * naming the version of each that is stored. A save writes only the records
 * whose version differs, so a change to the chat list never clones every saved
 * transcript on the main thread. The index is read in the same transaction as
 * the writes, so other tabs and a sign-out in between are always seen. */
import { createStore, promisifyRequest } from 'idb-keyval'

const INDEX_KEY = 'mobius-query-cache'
// Counts sign-outs. A page saves only while the count it restored under stands.
const SESSION_KEY = 'mobius-query-cache-session'
const RECORD_PREFIX = `${INDEX_KEY}/`
const store = createStore('keyval-store', 'keyval') // idb-keyval's own default
const recordKey = queryHash => RECORD_PREFIX + queryHash
// What a release from before this layout restores if it opens the index: nothing.
const EMPTY_CLIENT_STATE = { mutations: [], queries: [] }
let pageSession
const allRecords = () => IDBKeyRange.bound(RECORD_PREFIX, `${RECORD_PREFIX}\uffff`)

/** Differs whenever what a save would write for this query does. A background
 * save and a reload hand-off keep different lengths of the same transcript. */
function queryVersion({ state }) {
  return [state.dataUpdatedAt, state.dataUpdateCount, state.errorUpdateCount,
    state.status, state.isInvalidated, state.data?.messages?.length].join()
}

const storedSession = async records => (await promisifyRequest(records.get(SESSION_KEY))) ?? 0

/** The stored client, or undefined. A value saved by an earlier release holds
 * everything in one record and is returned as it is. */
export function readSavedQueryCache() {
  return store('readonly', async records => {
    // First, so a copy that cannot be read still lets this page save a new one.
    pageSession ??= await storedSession(records)
    const [index, saved] = await Promise.all([
      promisifyRequest(records.get(INDEX_KEY)), promisifyRequest(records.getAll(allRecords())),
    ])
    if (!index?.versions) return index
    const { versions, mutations, ...client } = index
    const byHash = new Map(saved.map(query => [query.queryHash, query]))
    const queries = Object.keys(versions).map(hash => byHash.get(hash)).filter(Boolean)
    return { ...client, clientState: { mutations, queries } }
  })
}

/** Make the stored copy equal `persistedClient`, all or nothing. Writes
 * nothing before this page's restore has begun, or once the owner has signed
 * out, in this tab or another. */
export async function writeSavedQueryCache({ clientState: { queries, mutations }, ...client }) {
  return store('readwrite', async records => {
    const [session, index] = await Promise.all([
      storedSession(records), promisifyRequest(records.get(INDEX_KEY)),
    ])
    if (session !== pageSession) return undefined
    const stored = index?.versions ?? {}
    const versions = Object.fromEntries(queries.map(query => [query.queryHash, queryVersion(query)]))
    try {
      // An earlier release may have replaced the index and left old records.
      if (!index?.versions) records.delete(allRecords())
      const changed = queries.filter(({ queryHash }) => stored[queryHash] !== versions[queryHash])
      const removed = Object.keys(stored).filter(hash => !(hash in versions))
      for (const query of changed) records.put(query, recordKey(query.queryHash))
      for (const hash of removed) records.delete(recordKey(hash))
      if (!index?.versions || changed.length || removed.length || mutations.length || index.mutations.length) {
        records.put({ ...client, clientState: EMPTY_CLIENT_STATE, mutations, versions }, INDEX_KEY)
      }
    } catch (error) {
      records.transaction.abort()
      throw error
    }
    return promisifyRequest(records.transaction)
  })
}

function eraseCopy(records) {
  records.delete(INDEX_KEY)
  records.delete(allRecords())
}

/** Erase the copy at sign-out, for good: no page open now, in any tab, may
 * bring the owner's chats back. Each saves again once it has reloaded. */
export function endSavedQueryCache() {
  return store('readwrite', async records => {
    records.put(await storedSession(records) + 1, SESSION_KEY)
    eraseCopy(records)
    return promisifyRequest(records.transaction)
  })
}

export function clearSavedQueryCache() {
  return store('readwrite', records => {
    eraseCopy(records)
    return promisifyRequest(records.transaction)
  })
}
