/* The owner's controls for the models one app provides, drawn over that app: which of them the chat model picker shows, and whether one runs background tasks. */
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { ArrowDown, ArrowUp, X } from '@openai/apps-sdk-ui/components/Icon'
import useDialogFocus from '../../hooks/useDialogFocus.js'
import { authQueries, modelQueries, settingsQueries } from '../../hooks/queries.js'
import { activeBackgroundOrder } from '../../lib/backgroundProviderOrder.js'
import { selectedCatalogModel } from '../../lib/modelCatalog.js'
import { resolveProviderAvailability } from '../../lib/providerAvailability.js'
import { providerInfoFor } from '../ChatView/providerRegistry.jsx'
import ChatModelsList from '../SettingsView/ChatModelsList.jsx'
import { BackgroundModel } from '../SettingsView/ProviderPage.jsx'
import { modelsForProvider, useBackgroundAgents } from '../SettingsView/useBackgroundAgents.js'
import useKeyAnswerGuard, { earlyAnswerHint } from '../SettingsView/useKeyAnswerGuard.js'
import '../SettingsView/SettingsView.css'
import '../SettingsView/SettingsPage.css'
import './AppModelControls.css'

// Mounting the list must not reload what the sheet just waited for.
const LIST_QUERIES = { retryOnMount: false }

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
 * Controls that sleep until they have been seen, still and untouched for a
 * moment (useKeyAnswerGuard). The app chooses when the sheet opens and what
 * sat under the pointer until then, and each control saves on one tap, so a
 * double tap or steady tapping there must not reach one. Asleep they are
 * `inert`, so a press lands on the wrapper, which hears it and waits again.
 * Once awake they stay awake, so the owner can flip several in a row.
 */
function WakesOnce({ awake, onAwake, children }) {
  const guard = useKeyAnswerGuard({ enabled: !awake })
  useEffect(() => { if (guard.active) onAwake() }, [guard.active, onAwake])
  return (
    <div {...guard.cardProps} onClickCapture={awake ? undefined : guard.counts}>
      <div inert={!awake}>{children}</div>
      {!awake && guard.early !== null && <p className="app-model-controls__early" role="status">{earlyAnswerHint()}</p>}
    </div>
  )
}

/**
 * Opened by the app through `window.mobius.modelControls.open()`; AppCanvas
 * draws it only in the owner's own shell. Settings only says which app
 * providers run background tasks and when each is tried, so this is where they
 * are managed. The rows are the ones a built-in provider's Settings page uses
 * (ProviderPage), saved the same way.
 */
export default function AppModelControls({ appId, onClose }) {
  const provider = `app-${appId}`
  const dialogRef = useRef(null)
  const titleId = useId()
  const statusQuery = authQueries.provider.statuses.useQuery()
  const registryQuery = modelQueries.registry.useQuery()
  const settingsQuery = settingsQueries.owner.useQuery()
  const prefsQuery = modelQueries.prefs.useQuery()
  const registry = registryQuery.data
  const [awake, setAwake] = useState(false)
  const wake = useCallback(() => setAwake(true), [])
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
  const active = activeBackgroundOrder(rows, configuredProviders)
  const inBackground = active.includes(provider)
  // The controls appear together, with what was saved, so none turns up late
  // or moves under a finger once they are awake. Only the sheet tries a failed
  // read again, as it opens or the connection returns; the controls then leave
  // and come back asleep.
  const loading = statusQuery.isPending
    || (connected && [registryQuery, settingsQuery, prefsQuery].some(query => query.isPending))
  const shown = connected && !loading
  if (awake && !shown) setAwake(false)

  return (
    <div className="canvas-file-export app-model-controls" role="dialog" aria-modal="true"
      aria-labelledby={titleId} tabIndex={-1} ref={dialogRef}
      onPointerDown={(event) => { if (event.target === event.currentTarget && (awake || !shown)) onClose() }}>
      <div className="app-model-controls__card m-dialog">
        <header className="app-model-controls__head">
          <h2 id={titleId}>{info.label} models</h2>
          <button type="button" className="app-model-controls__close" aria-label="Close" onClick={onClose}>
            <X width={18} height={18} aria-hidden="true" />
          </button>
        </header>
        <div className="app-model-controls__body">
          {!shown ? (
            <p className="settings-group__desc" role="status">
              {loading ? 'Loading…' : statusQuery.isError ? 'Could not check the connection. Try again later.'
                : `Connect ${info.label} in this app first. Its models then appear in the chat model picker.`}
            </p>
          ) : (
            <WakesOnce awake={awake} onAwake={wake}>
              <section className="settings-group" aria-labelledby={`${titleId}-chat`}>
                <div className="settings-group__head">
                  <div className="settings-group__heading">
                    <h3 className="settings-group__title" id={`${titleId}-chat`}>Chat models</h3>
                    <p className="settings-group__desc">Switched-on models appear in the chat model picker.</p>
                  </div>
                </div>
                <div className="settings-list"><ChatModelsList provider={provider} backgroundModel={inBackground ? row.model : ''} queryOptions={LIST_QUERIES} /></div>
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
            </WakesOnce>
          )}
        </div>
      </div>
    </div>
  )
}
