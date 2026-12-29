import { useCallback, useRef, useState } from 'react'
import { api } from '../../api/client.js'
import { settingsQueries } from '../../hooks/queries.js'

const DEFAULT_CHOICE = { enabled: true, model: null, effort: null }

/**
 * The owner's helper choice per provider, saved as it changes. Saves run one
 * at a time so the last choice made is the last one stored; a failed save
 * shows the stored choice again with the reason.
 */
export default function useHelperAgents({ queryClient, saved }) {
  const [drafts, setDrafts] = useState({})
  const [errors, setErrors] = useState({})
  const chain = useRef(Promise.resolve())
  const latest = useRef({})

  const change = useCallback((provider, choice) => {
    const attempt = (latest.current[provider] || 0) + 1
    latest.current[provider] = attempt
    setDrafts(current => ({ ...current, [provider]: choice }))
    setErrors(current => ({ ...current, [provider]: '' }))
    chain.current = chain.current.then(async () => {
      let error = ''
      try {
        const res = await api.settings.save({ helper_agents: { [provider]: choice } })
        if (!res.ok) error = 'That change was not saved. Try again.'
      } catch {
        error = 'That change was not saved. Check your connection and try again.'
      }
      await settingsQueries.owner.invalidate(queryClient)
      // A newer choice for this provider is already showing and being saved.
      if (latest.current[provider] !== attempt) return
      setDrafts(({ [provider]: _settled, ...rest }) => rest)
      setErrors(current => ({ ...current, [provider]: error }))
    })
    return chain.current
  }, [queryClient])

  // A server that does not know helper choices yet offers no section.
  const forProvider = (provider) => (saved ? {
    choice: drafts[provider] || saved[provider] || DEFAULT_CHOICE,
    error: errors[provider] || '',
    onChange: (choice) => change(provider, choice),
  } : null)

  return { forProvider }
}
