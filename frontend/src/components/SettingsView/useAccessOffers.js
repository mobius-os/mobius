/* The actions behind "Offered to you" and "Who has access to your Möbius": offers by
   @handle (send, withdraw, accept, decline), a pasted connect command, full
   access, reconnect and revoke.

   An action's own answer decides what it says, at once; the lists refresh on
   their own and never hold it. After an offer answer, sending or answering
   another offer waits for a read of the offers list made after it, so nothing
   goes out twice (`settling`); withdrawing stays independent per offer. A lost
   or failed answer (no response, or a 5xx) leaves the outcome unknown: the
   polled list is then the only thing shown, never a guess. */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { apiFetch } from '../../api/client.js'
import { REVOKE_THERE, grantReady, sentOfferNotice } from '../../lib/devices.js'
import { DEVICE_LISTS } from './deviceLists.js'
import { ServerRefusal, serverRefusal } from './useKeyedActions.js'

const json = body => ({ headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
const send = (path, options) => apiFetch(path, options).catch(() => null)

async function unknownOutcome(response, message) {
  const reason = response ? (await serverRefusal(response)).message : ''
  return new ServerRefusal(reason ? `${message} Möbius said: ${reason}` : message)
}

export default function useAccessOffers({ outbound, offers, hosts, action, setNotice }) {
  const queryClient = useQueryClient()
  const { run, pending } = action
  // The offers list revision an answer left, until a newer read replaces it.
  const [offersCheck, setOffersCheck] = useState(null)
  const [withdrawChecks, setWithdrawChecks] = useState({})
  const [reconnectCheck, setReconnectCheck] = useState(null)
  const reconnectGeneration = useRef({})

  const offersReady = offers.status === 'ready'
  const awaitingRead = revision => !offersReady || offers.revision === revision
  const settling = offersCheck !== null && awaitingRead(offersCheck)
  const settlingWithdrawIds = Object.keys(withdrawChecks).filter(id => awaitingRead(withdrawChecks[id]))

  useEffect(() => {
    if (!offersReady) return
    setWithdrawChecks(current => {
      const live = Object.fromEntries(Object.entries(current).filter(([, revision]) => revision === offers.revision))
      return Object.keys(live).length === Object.keys(current).length ? current : live
    })
  }, [offers.revision, offersReady])

  // The local change (none unless given) drops older reads still out and marks
  // the list as it stood, so `settling` holds until a later read lands.
  const settleOffers = (change = items => items, withdrawnId = null) => {
    offers.update(change)
    const revision = queryClient.getQueryState(DEVICE_LISTS.offers.key)?.dataUpdatedAt ?? 0
    setOffersCheck(revision)
    if (withdrawnId) setWithdrawChecks(current => ({ ...current, [withdrawnId]: revision }))
    offers.reload()
  }

  const ready = draft => grantReady({
    ...draft,
    connectionsShown: outbound.status === 'ready' || outbound.status === 'stale',
    stale: outbound.status === 'stale',
    offersPaused: !offersReady || settling,
    pending,
    agentSupported: outbound.data?.agent_access === true,
  })

  // Each resolves to whether the form may close.
  const sendOffer = draft => ready({ ...draft, via: 'handle' }) && run('send-offer', async () => {
    const who = `@${draft.handle.trim().replace(/^@/, '')}`
    const response = await send('/connect/offers', { method: 'POST', ...json({ handle: draft.handle.trim(), agent: draft.agent }) })
    if (response && !response.ok && response.status < 500) throw await serverRefusal(response)
    const sent = response?.ok ? await response.json().catch(() => null) : null
    const notice = sentOfferNotice(sent, who, response?.status === 202)
    settleOffers()
    outbound.reload()
    if (!notice) throw await unknownOutcome(response?.ok ? null : response, `Couldn’t confirm whether the offer to ${who} was sent. Check the offers listed here before sending it again.`)
    setNotice(notice)
  }, 'Couldn’t send the offer.')

  const grantByCommand = draft => ready({ ...draft, via: 'command' }) && run('grant-access', async () => {
    const response = await apiFetch('/connect/outbound', { method: 'POST', ...json({ label: draft.label.trim(), command: draft.command.trim(), agent: draft.agent }) })
    if (!response.ok) throw await serverRefusal(response)
    outbound.reload()
  }, 'Couldn’t confirm that access was given. Check the list before trying again.')

  // Withdrawing only cancels a waiting offer, and the platform answers the same
  // whether or not they had already accepted it. So it never says access
  // ended: a gone offer may now be access, which only Revoke removes.
  const withdraw = offer => run(`withdraw:${offer.id}`, async () => {
    const who = `@${offer.handle}`
    const response = await send(`/connect/offers/sent/${offer.id}`, { method: 'DELETE' })
    const answered = response && response.status < 500
    if (answered && !response.ok && response.status !== 404) throw await serverRefusal(response)
    outbound.reload()
    settleOffers(items => items, offer.id)
    if (!answered) {
      throw await unknownOutcome(response, `Couldn’t confirm whether the offer to ${who} was withdrawn. If they already accepted it, withdrawing doesn’t remove their access; end it ${REVOKE_THERE}.`)
    }
    setNotice(`The offer to ${who} is no longer waiting. If they already accepted it, withdrawing doesn’t remove their access; end it ${REVOKE_THERE}.`)
  }, 'Couldn’t withdraw the offer.')

  const accept = offer => run(`accept:${offer.id}`, async () => {
    const response = await send(`/connect/offers/received/${offer.id}/accept`, { method: 'POST' })
    if (response && !response.ok && response.status < 500) throw await serverRefusal(response)
    // Only the platform's saved state says it was accepted; a lost answer may
    // still have added the machine.
    const accepted = (response?.ok ? await response.json().catch(() => null) : null)?.status === 'accepted'
    settleOffers(accepted ? items => items.filter(item => item.id !== offer.id) : undefined)
    hosts.reload()
    if (!accepted) {
      throw await unknownOutcome(response?.ok ? null : response, `Couldn’t confirm that @${offer.from_handle}’s offer was accepted. Check Devices you control before answering it again.`)
    }
  }, `Couldn’t accept @${offer.from_handle}’s offer.`)

  const decline = offer => run(`decline:${offer.id}`, async () => {
    const response = await send(`/connect/offers/received/${offer.id}/decline`, { method: 'POST' })
    const answered = response && response.status < 500
    // A 404 with the platform's own reason means it's already gone.
    if (answered && !response.ok && response.status !== 404) throw await serverRefusal(response)
    settleOffers(answered ? items => items.filter(item => item.id !== offer.id) : undefined)
    if (!answered) throw await unknownOutcome(response, `Couldn’t confirm that @${offer.from_handle}’s offer was declined.`)
  }, 'Couldn’t decline the offer.')

  const setFullAccess = (connection, agent) => run(`agent:${connection.id}`, async () => {
    const response = await apiFetch(`/connect/outbound/${connection.id}`, { method: 'PATCH', ...json({ agent }) })
    if (!response.ok) throw await serverRefusal(response)
    await outbound.reload()
  }, 'Couldn’t confirm the Full access change. Check the list before trying again.')

  const reconnect = connection => run(`reconnect:${connection.id}`, async () => {
    const response = await apiFetch(`/connect/outbound/${connection.id}/reconnect`, { method: 'POST' })
    if (!response.ok) throw await serverRefusal(response)
    // Mark the list as it stands when the refresh begins (this no-op change
    // also drops any older read), so the check below can tell a read made
    // after the reconnect from one made before it.
    outbound.update(items => items)
    const revision = queryClient.getQueryState(DEVICE_LISTS.outbound.key)?.dataUpdatedAt ?? 0
    const generation = (reconnectGeneration.current[connection.id] || 0) + 1
    reconnectGeneration.current[connection.id] = generation
    // The POST's answer, not a possibly hung list read, releases this action.
    outbound.reload().then(() => {
      if (generation === reconnectGeneration.current[connection.id]) setReconnectCheck({ id: connection.id, label: connection.label, revision })
    })
  }, `Couldn’t confirm that ${connection.label} is reconnecting. Check its status before trying again.`)

  // Say only what a list read after the reconnect shows.
  useEffect(() => {
    if (!reconnectCheck) return
    setReconnectCheck(null)
    const { id, label, revision } = reconnectCheck
    const observed = outbound.status === 'ready' && outbound.revision !== revision
    const now = outbound.items.find(item => item.id === id)
    if (!observed) setNotice(`Couldn’t confirm that ${label} reconnected. Its status shows here once the list refreshes.`)
    else if (!now) setNotice(`${label} is no longer listed here, so it isn’t known whether it reconnected.`)
    else if (!now.online && ['error', 'ended'].includes(now.status)) {
      setNotice(`${label} still shows as stopped. If it stays stopped, try Reconnect again or remove it.`)
    }
  }, [reconnectCheck, outbound.items, outbound.status, outbound.revision, setNotice])

  const revoke = useCallback(connection => run(`revoke:${connection.id}`, async () => {
    const response = await apiFetch(`/connect/outbound/${connection.id}`, { method: 'DELETE' })
    if (!response.ok && response.status !== 404) throw await serverRefusal(response)
    const result = response.ok ? await response.json().catch(() => null) : null
    reconnectGeneration.current[connection.id] = (reconnectGeneration.current[connection.id] || 0) + 1
    // Access always ends here; only the other Möbius's own record may lag.
    setNotice(result?.remote_notified === false
      ? `${connection.label} no longer has access. Its Möbius couldn’t be reached, so it may still list this connection as offline.`
      : null)
    outbound.update(items => items.filter(item => item.id !== connection.id))
    await outbound.reload()
  }, 'Couldn’t confirm that access was revoked.'), [run, outbound, setNotice])

  return { ready, sendOffer, grantByCommand, withdraw, accept, decline, setFullAccess, reconnect, revoke, settling, settlingWithdrawIds }
}
