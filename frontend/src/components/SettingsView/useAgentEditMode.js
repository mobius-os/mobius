/** The server's "Let the agent change Möbius itself" switch: read on every
 * Settings visit, saved only by the owner's own tap. */
import { useCallback, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { platformEditModeQueries } from '../../hooks/queries.js'
import { confirmDialog } from '../../lib/confirmDialog.js'
import { chooseEditMode, EDIT_MODE_CONFIRM } from '../../lib/agentEditMode.js'

const SAVE_FAILED = 'Could not save this. Try again.'

async function saveEditMode(allowed) {
  const response = await api.platform.saveEditMode(allowed)
  const body = await response.json().catch(() => null)
  if (!response.ok || typeof body?.agent_may_change_mobius !== 'boolean') {
    const detail = body?.detail
    throw new Error((typeof detail === 'string' && detail) || SAVE_FAILED)
  }
  return body
}

export default function useAgentEditMode({ active = true } = {}) {
  const queryClient = useQueryClient()
  const { key, useQuery } = platformEditModeQueries.current
  const query = useQuery({ enabled: active })
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')

  const change = useCallback(async next => {
    setError('')
    setSaving(true)
    try {
      const saved = await chooseEditMode(next, { confirm: () => confirmDialog(EDIT_MODE_CONFIRM), save: saveEditMode })
      if (saved) queryClient.setQueryData(key, saved)
    } catch (err) {
      setError(err?.message || SAVE_FAILED)
    } finally {
      setSaving(false)
    }
  }, [queryClient, key])

  return {
    allowed: query.data?.agent_may_change_mobius,
    loadError: query.isError,
    saving,
    error,
    change,
  }
}
