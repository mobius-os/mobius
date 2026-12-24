/** Claude's "Context limit" row: the size at which a long chat is compacted.
 * Default leaves the choice to Anthropic, which changes it remotely. */
import { useState } from 'react'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import { useQueryClient } from '@tanstack/react-query'
import { api } from '../../api/client.js'
import { modelQueries, settingsQueries } from '../../hooks/queries.js'
import { formatRoundedTokenCount } from '../ChatView/brainUsage.js'

const LIMITS = [200, 300, 400, 500, 600, 700, 800, 900, 1000].map(thousands => thousands * 1000)

/** The offered sizes, plus a saved one that is not among them. */
export function contextLimitChoices(saved) {
  if (!saved || LIMITS.includes(saved)) return LIMITS
  return [...LIMITS, saved].sort((a, b) => a - b)
}

export default function ClaudeContextLimit() {
  const queryClient = useQueryClient()
  const { data } = settingsQueries.owner.useQuery()
  const [saving, setSaving] = useState(null)
  const [failed, setFailed] = useState(false)
  const saved = data?.claude_compact_window
  const shown = saving ? saving.limit : saved

  async function change(event) {
    const limit = Number(event.target.value) || null
    setSaving({ limit })
    setFailed(false)
    try {
      const response = await api.settings.save({ claude_compact_window: limit })
      if (!response.ok) throw new Error('context limit save failed')
      queryClient.setQueryData(settingsQueries.owner.key, current => (
        current && { ...current, claude_compact_window: limit }
      ))
      // The model list carries the size each chat's context gauge counts up to.
      void modelQueries.registry.invalidate(queryClient)
    } catch {
      setFailed(true)
    } finally {
      // The list stays usable while saving, so keyboard focus is not lost; a
      // newer choice made meanwhile keeps showing until its own save ends.
      setSaving(current => (current?.limit === limit ? null : current))
    }
  }

  return (
    <div className="settings-item provider-usage__limit">
      <label className="settings-item__body" htmlFor="settings-claude-context-limit">
        <span className="settings-item__title">Context limit</span>
        <span className="settings-item__sub settings-item__sub--wrap">
          Chats compact near this size (default about 400k). Higher uses more.
        </span>
        {failed && (
          <span className="settings-message settings-message--error provider-usage__msg" role="alert">
            Could not save the limit. Try again.
          </span>
        )}
      </label>
      <span className="provider-usage__limit-field">
        <select
          id="settings-claude-context-limit"
          className="provider-usage__limit-select"
          value={shown || ''}
          disabled={saved === undefined}
          onChange={change}
        >
          <option value="">Default</option>
          {contextLimitChoices(shown).map(limit => (
            <option key={limit} value={limit}>{formatRoundedTokenCount(limit)}</option>
          ))}
        </select>
        <ChevronDown className="provider-usage__limit-chevron" width={14} height={14} aria-hidden="true" />
      </span>
    </div>
  )
}
