/* The owner's controls for the models one app provides, drawn over that app: which of them the chat model picker shows, and whether one runs background tasks. */
import { useId, useRef } from 'react'
import { ArrowDown, ArrowUp, X } from '@openai/apps-sdk-ui/components/Icon'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { authQueries, modelQueries } from '../../hooks/queries.js'
import { selectedCatalogModel } from '../../lib/modelCatalog.js'
import { resolveProviderAvailability } from '../../lib/providerAvailability.js'
import { providerInfoFor } from '../ChatView/providerRegistry.jsx'
import ChatModelsList from '../SettingsView/ChatModelsList.jsx'
import { BackgroundModel } from '../SettingsView/ProviderPage.jsx'
import { modelsForProvider, useBackgroundAgents } from '../SettingsView/useBackgroundAgents.js'
import '../SettingsView/SettingsView.css'
import '../SettingsView/SettingsPage.css'
import './AppModelControls.css'

// Its place among the providers that run background tasks, which are tried in order.
function BackgroundOrder({ label, order, provider, statuses, onMove }) {
  const at = order.indexOf(provider)
  const before = at > 0 ? providerInfoFor(order[at - 1], statuses).label : ''
  return (
    <div className="settings-item">
      <span className="settings-item__body">
        <span className="settings-item__title">Order</span>
        <span className="settings-item__sub">{before ? `Tried after ${before}` : 'Tried first'}</span>
      </span>
      <span className="settings-item__trail">
        <button type="button" className="app-model-controls__move" disabled={at === 0}
          aria-label={`Use ${label} earlier`} onClick={() => onMove(at, at - 1)}>
          <ArrowUp width={18} height={18} aria-hidden="true" />
        </button>
        <button type="button" className="app-model-controls__move" disabled={at === order.length - 1}
          aria-label={`Use ${label} later`} onClick={() => onMove(at, at + 1)}>
          <ArrowDown width={18} height={18} aria-hidden="true" />
        </button>
      </span>
    </div>
  )
}

/**
 * Opened by the app through `window.mobius.modelControls.open()`; AppCanvas
 * draws it only in the owner's own shell. Settings lists no app provider, so
 * this is where they are managed. The rows are the ones a built-in provider's
 * Settings page uses (ProviderPage), saved the same way.
 */
export default function AppModelControls({ appId, onClose }) {
  const provider = `app-${appId}`
  const dialogRef = useRef(null)
  const titleId = useId()
  const statusQuery = authQueries.provider.statuses.useQuery()
  const registry = modelQueries.registry.useQuery().data
  const { configuredProviders } = resolveProviderAvailability(statusQuery)
  const { rows, error, setChoice, move } = useBackgroundAgents(configuredProviders)
  useDialogFocus({
    // The sheet itself, not a control: no focus ring appears before the owner uses the keyboard.
    containerRef: dialogRef, initialFocusRef: dialogRef, onClose,
  })

  const info = providerInfoFor(provider, statusQuery.data)
  const models = modelsForProvider(registry, provider)
  const connected = configuredProviders.has(provider)
  const row = rows.find(candidate => candidate.provider === provider)
  const active = rows.filter(candidate => configuredProviders.has(candidate.provider) && candidate.enabled !== false)
    .map(candidate => candidate.provider)
  const inBackground = active.includes(provider)

  return (
    <div className="canvas-file-export app-model-controls" role="dialog" aria-modal="true"
      aria-labelledby={titleId} tabIndex={-1} ref={dialogRef}
      onPointerDown={(event) => { if (event.target === event.currentTarget) onClose() }}>
      <div className="app-model-controls__card m-dialog">
        <header className="app-model-controls__head">
          <h2 id={titleId}>{info.label} models</h2>
          <button type="button" className="app-model-controls__close" aria-label="Close" onClick={onClose}>
            <X width={18} height={18} aria-hidden="true" />
          </button>
        </header>
        <div className="app-model-controls__body">
          {!connected ? (
            <p className="settings-group__desc" role="status">
              {statusQuery.isPending ? 'Loading…' : statusQuery.isError ? 'Could not check the connection. Try again later.'
                : `Connect ${info.label} in this app first. Its models then appear in the chat model picker.`}
            </p>
          ) : (
            <>
              <section className="settings-group" aria-labelledby={`${titleId}-chat`}>
                <div className="settings-group__head">
                  <div className="settings-group__heading">
                    <h3 className="settings-group__title" id={`${titleId}-chat`}>Chat models</h3>
                    <p className="settings-group__desc">Switched-on models appear in the chat model picker.</p>
                  </div>
                </div>
                <div className="settings-list"><ChatModelsList provider={provider} backgroundModel={inBackground ? row.model : ''} /></div>
              </section>
              {row && (
                <section className="settings-group" aria-labelledby={`${titleId}-background`}>
                  <div className="settings-group__head">
                    <div className="settings-group__heading">
                      <h3 className="settings-group__title" id={`${titleId}-background`}>Background tasks</h3>
                      <p className="settings-group__desc">The model used when background work runs on {info.label}.</p>
                    </div>
                  </div>
                  <div className="settings-list">
                    <BackgroundModel
                      provider={provider}
                      info={info}
                      models={models}
                      enabled={row.enabled !== false}
                      model={selectedCatalogModel(registry, provider, row.model)}
                      effort={row.effort}
                      onModelChange={(model, effort) => setChoice(provider, {
                        enabled: !!model, model, ...(model ? { effort: effort ?? null } : {}),
                      })}
                      onEffortChange={(effort) => setChoice(provider, { effort })}
                    />
                    {inBackground && active.length > 1 && (
                      <BackgroundOrder label={info.label} order={active} provider={provider} statuses={statusQuery.data}
                        onMove={(from, to) => move(from, to, new Set(active))} />
                    )}
                  </div>
                  {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}
                </section>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
