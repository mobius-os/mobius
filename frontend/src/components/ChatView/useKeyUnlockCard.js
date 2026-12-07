/*
 * The Unlock card: a saved key card whose block carries `key_request.unlock`
 * (backend/app/key_request_cards.py unlock_card_payload). Möbius draws it when
 * an agent may use a key that is locked. The owner types the vault password
 * here and the browser sends it straight to the owner-only unlock route; the
 * card's answer records only Unlock or Not now, never the password.
 * It returns the same shape as useKeyRequestCard, so QuestionCard treats both alike.
 */
import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api, isSharedBrowserAuth, jsonOrThrow } from '../../api/client.js'
import { KEYS_QUERY, useKeys } from '../SettingsView/keysQueries.js'
import useKeyAnswerGuard from '../SettingsView/useKeyAnswerGuard.js'
import { KEY_ALLOW } from './keyRequestCardState.js'

/**
 * ``pending`` while the key is locked, ``allowed`` once it is open (unlocked
 * in Settings meanwhile, or never locked), ``gone`` when it no longer
 * exists; otherwise the same loading and access states as every key card.
 */
export function keyUnlockCardState({ key, owner, live = true, keys = {} }) {
  if (!owner) return 'guest'
  if (!live) return 'idle'
  if (keys.error) return 'error'
  if (!keys.data) return 'loading'
  if (!keys.data.available) return 'unavailable'
  const record = (keys.data.keys || []).find(item => item.name === key)
  if (!record) return 'gone'
  return record.locked && !record.unlocked_until ? 'pending' : 'allowed'
}

/** Null for any other card; else the Unlock card's live state and answer. */
export default function useKeyUnlockCard(keyRequest, { live }) {
  const owner = !isSharedBrowserAuth()
  const keysQuery = useKeys({ enabled: Boolean(keyRequest) && live && owner })
  const queryClient = useQueryClient()
  const [password, setPassword] = useState('')
  const state = keyUnlockCardState({
    key: keyRequest?.key, owner, live, keys: { data: keysQuery.data, error: keysQuery.error },
  })
  const guard = useKeyAnswerGuard({ enabled: Boolean(keyRequest) && state === 'pending' })
  if (!keyRequest) return null
  const minutes = keysQuery.data?.lock?.unlock_minutes || 60
  return {
    state,
    unlock: true,
    request: keyRequest,
    minutes,
    guard,
    hidesAllow: false,
    needsValue: state === 'pending',
    password,
    setPassword,
    ready: kind => kind !== KEY_ALLOW || state !== 'pending' || password.length > 0,
    /** Unlock in the vault first (the owner's own input); throws to keep the card open. */
    async settle(kind) {
      if (kind === KEY_ALLOW && state === 'pending') {
        await jsonOrThrow(await api.keys.unlock(keyRequest.key, password), 'Unlock')
        setPassword('')
      } else if (kind === KEY_ALLOW && state === 'gone') {
        throw new Error('This key no longer exists. Choose Not now.')
      }
      void queryClient.invalidateQueries({ queryKey: KEYS_QUERY })
    },
  }
}
