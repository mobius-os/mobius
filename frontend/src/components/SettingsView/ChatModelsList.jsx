/* One provider's chat models on its Settings page, each with a switch for whether it appears in the chat picker; changes save as you toggle. Older models the owner does not use fold under one row. */
import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { ChevronDown } from '@openai/apps-sdk-ui/components/Icon'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import '../ui/Switch.css'
import { modelQueries } from '../../hooks/queries.js'
import { catalogProviders } from '../../lib/modelCatalog.js'
import { GEMINI_PAID_ONLY_MODELS } from '../ProviderAuth/GeminiConnection.jsx'

/**
 * Picker visibility is one owner-wide list of hidden model ids. Each switch
 * shows its change at once and saves only that model
 * (modelQueries.prefs.saveChanges), so a switch here can never overwrite a
 * change made on another page. Rendered only for a connected provider. When
 * the saved list could not be read, the switches stay off-limits rather than
 * showing a state that is not the owner's.
 *
 * The provider's first FIRST_MODELS models, in the provider's order, stay
 * shown, and so does any later one that is switched on or is
 * `backgroundModel`. The rest fold under one row that opens in place, when
 * that hides at least FOLD_MIN models. Which rows fold is decided once when
 * the page has its data and kept for the visit, so a switch never moves
 * away from the pointer or focus that just flipped it. Until then only the
 * first models show, so the list grows into place rather than shrinking.
 *
 * `queryOptions` go to its reads: AppModelControls, which waits for them before
 * it shows the list, tries a failed one again itself.
 */
const FIRST_MODELS = 5
const FOLD_MIN = 3

export function foldedModelIds(models, hidden, backgroundModel) {
  const ids = models.map((model) => model.id)
    .filter((id, index) => index >= FIRST_MODELS && hidden.has(id) && id !== backgroundModel)
  return new Set(ids.length >= FOLD_MIN ? ids : [])
}

export default function ChatModelsList({ provider, backgroundModel = '', queryOptions }) {
  const queryClient = useQueryClient()
  const registryQuery = modelQueries.registry.useQuery(queryOptions)
  const prefsQuery = modelQueries.prefs.useQuery(queryOptions)
  const [error, setError] = useState('')
  const [fold, setFold] = useState({ provider: null, ids: new Set(), open: false })
  const rows = catalogProviders(registryQuery.data)?.[provider]
  const models = Array.isArray(rows) ? rows : []
  const { prefs, unavailable } = modelQueries.prefs.view(prefsQuery)
  const hidden = new Set(prefs?.hidden_ids || [])
  // Settings reuses this list across providers, so each provider decides afresh.
  if (fold.provider !== provider && models.length && prefs) {
    setFold({ provider, ids: foldedModelIds(models, hidden, backgroundModel), open: false })
  }
  const folded = fold.provider === provider ? fold.ids : new Set()

  const setVisible = async (modelId, visible) => {
    setError('')
    const saved = await modelQueries.prefs.saveChanges(queryClient, { [modelId]: !visible })
    setError(saved ? '' : 'Could not save that change. Try again.')
  }

  if (!models.length) {
    return (
      <div className="settings-item">
        <span className="settings-item__body">
          <span className="settings-item__sub">
            {registryQuery.isPending || prefsQuery.isPending ? 'Loading models…' : 'No chat models are available right now.'}
          </span>
        </span>
      </div>
    )
  }

  const message = unavailable ? 'Could not load which models are shown. Try again later.' : error
  const modelRow = (model, index) => {
    const visible = !hidden.has(model.id)
    const label = model.label || model.id
    const switchId = `chat-model-${provider}-${model.id}`.replace(/[^A-Za-z0-9_-]/g, '-')
    const paidOnly = provider === 'gemini' && GEMINI_PAID_ONLY_MODELS.has(model.id)
    const paidBadgeId = paidOnly ? `${switchId}-paid` : undefined
    // In a folding list, a later model kept up for background work says why.
    const backgroundBadgeId = folded.size && index >= FIRST_MODELS && model.id === backgroundModel
      ? `${switchId}-background` : undefined
    const describedBy = [paidBadgeId, backgroundBadgeId].filter(Boolean).join(' ') || undefined
    return (
      <div className="settings-item" key={model.id}>
        <span className="settings-item__body">
          <label className="settings-item__title" htmlFor={switchId}>{label}</label>
          {provider !== 'mobius' && label !== model.id && <span className="settings-item__sub">{model.id}</span>}
        </span>
        <span className="settings-item__trail">
          {backgroundBadgeId && <span id={backgroundBadgeId} className="settings-badge settings-badge--plain">Background</span>}
          {paidOnly && (
            <span id={paidBadgeId} className="settings-badge settings-badge--plain">Paid</span>
          )}
          <Switch
            className="settings-switch"
            id={switchId}
            aria-describedby={describedBy}
            checked={visible}
            disabled={unavailable || prefsQuery.isPending}
            onCheckedChange={(next) => setVisible(model.id, next)}
          />
        </span>
      </div>
    )
  }
  const shown = prefs
    ? models.filter((model) => !folded.has(model.id) || model.id === backgroundModel)
    : models.slice(0, FIRST_MODELS)
  const rest = prefs ? models.filter((model) => !shown.includes(model)) : []
  const panelId = `chat-models-${provider}-older`.replace(/[^A-Za-z0-9_-]/g, '-')
  return (
    <>
      {shown.map((model) => modelRow(model, models.indexOf(model)))}
      {rest.length > 0 && (
        <button
          type="button"
          className="settings-item settings-item--fold"
          aria-expanded={fold.open}
          aria-controls={panelId}
          onClick={() => setFold((current) => ({ ...current, open: !current.open }))}
        >
          <span className="settings-item__body">
            <span className="settings-item__title">{fold.open ? 'Show fewer' : `Show ${rest.length} older ${rest.length === 1 ? 'model' : 'models'}`}</span>
          </span>
          <ChevronDown className="settings-item__chevron" width={16} height={16} aria-hidden="true" />
        </button>
      )}
      {rest.length > 0 && fold.open && (
        <div className="settings-fold-panel" id={panelId}>{rest.map((model) => modelRow(model, models.indexOf(model)))}</div>
      )}
      {message && <div className="settings-item-panel"><p className="settings-message settings-message--error" role="alert">{message}</p></div>}
    </>
  )
}
