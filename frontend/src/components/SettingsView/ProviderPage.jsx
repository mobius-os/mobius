/* One AI provider's Settings page: usage, access, background tasks, chat models, and the connection, each as its own section. */
import { useState } from 'react'
import ModelSheet from '../ui/ModelSheet.jsx'
import ChatModelsList from './ChatModelsList.jsx'
import { modelEfforts, validEffort } from '../ui/modelEfforts.js'
import { AI_STUDIO, GoogleLink } from '../ProviderAuth/GeminiConnection.jsx'

export function backgroundModelEffort(providerEfforts, model, previousEffort) {
  return validEffort(modelEfforts(providerEfforts, model), previousEffort, model?.default_effort)
}

function BackgroundModel({ provider, info, models, enabled, model, effort, onModelChange, onEffortChange }) {
  const [sheetOpen, setSheetOpen] = useState(false)
  const Logo = info?.Logo
  const label = info?.label || provider
  const selectedModel = enabled ? model : ''
  const selectedRow = models.find((m) => m.id === selectedModel)
  const efforts = info?.efforts || []
  const selectedEfforts = modelEfforts(efforts, selectedRow)
  const effortLabel = enabled
    ? (selectedEfforts.find((e) => e.value === effort)?.label || '')
    : ''
  const selectedEffortIndex = Math.max(
    0,
    selectedEfforts.findIndex((candidate) => candidate.value === effort),
  )
  const triggerLabel = enabled
    ? (selectedRow?.label || selectedModel || 'Choose model')
    : 'None'
  // This page is one fixed provider, so the sheet lists only its models plus
  // "None", which takes the provider out of background work. Effort lives in
  // the sheet under the chosen model because each model has its own scale.
  const groups = [{
    key: provider,
    label,
    Logo,
    models,
  }]

  return (
    <>
      <button
        type="button"
        className={`settings-item settings-model-row${enabled ? '' : ' settings-model-row--off'}`}
        title={selectedModel || triggerLabel}
        onClick={() => setSheetOpen(true)}
        aria-haspopup="dialog"
        aria-label={`${label} background model: ${triggerLabel}${effortLabel ? `, ${effortLabel} effort` : ''}`}
      >
        <span className="settings-item__body">
          <span className="settings-item__title">{triggerLabel}</span>
          <span className="settings-item__sub">
            {enabled
              ? (effortLabel ? `${effortLabel} effort` : 'Used for background tasks')
              : 'Not used for background tasks'}
          </span>
        </span>
        {enabled && effortLabel && (
          <span className="settings-bg-row__effort-visual" aria-hidden="true">
            {selectedEfforts.map((candidate, index) => (
              <span
                key={candidate.value}
                className={
                  'settings-bg-row__effort-dot'
                  + (index <= selectedEffortIndex ? ' settings-bg-row__effort-dot--filled' : '')
                  + (index === selectedEffortIndex ? ' settings-bg-row__effort-dot--on' : '')
                }
              />
            ))}
          </span>
        )}
      </button>
      <ModelSheet
        open={sheetOpen}
        onClose={() => setSheetOpen(false)}
        title={`${label} model`}
        groups={groups}
        provider={enabled ? provider : ''}
        model={selectedModel}
        efforts={efforts}
        effort={effort}
        configuredProviders={new Set([provider])}
        onEffortChange={onEffortChange}
        onPick={(pid, id, pickedModel) => {
          onModelChange(id, backgroundModelEffort(efforts, pickedModel, effort))
        }}
        allowNone
        noneLabel="None (disable)"
        onNone={() => onModelChange('')}
      />
    </>
  )
}

/**
 * Layout for one provider page. The parent owns data and side effects and
 * passes ready sections: `usage` (the Usage section), `access` (provider-
 * specific sections such as Möbius model access) and `connection` (the
 * connect/reconnect/disconnect panel). `signInNotice` (signInExpiryNotice)
 * lifts Connection above model controls when the page opens with a
 * reconnect due; the order is fixed for that visit, so a notice that appears
 * or clears later never moves the section being used.
 * `chatModelsRef` and `chatModelsAttention` let a Settings request (the
 * `models` section) land on Chat models.
 */
export default function ProviderPage({
  provider,
  info,
  models,
  configured,
  enabled,
  model,
  effort,
  onModelChange,
  onEffortChange,
  usage = null,
  access = null,
  connection = null,
  connectionDetails = [],
  signInNotice = null,
  chatModelsRef = null,
  chatModelsAttention = false,
}) {
  // Decided when a provider's page opens (Settings reuses this component
  // across providers, so a new provider decides afresh).
  const [opened, setOpened] = useState(() => ({ provider, connectionFirst: !!signInNotice }))
  if (opened.provider !== provider) setOpened({ provider, connectionFirst: !!signInNotice })
  const connectionFirst = opened.provider === provider ? opened.connectionFirst : !!signInNotice
  const details = signInNotice
    ? [{
        label: 'Sign-in',
        // The date is visible text, not a hover title, so touch screens and
        // screen readers reach it too.
        value: (
          <span className="settings-signin-notice">
            <span className="settings-badge settings-badge--warning">{signInNotice.label}</span>
            <span className="settings-signin-notice__when">{signInNotice.title}</span>
          </span>
        ),
      }, ...connectionDetails]
    : connectionDetails
  const connectionSection = connection && (
    <section key="connection" className="settings-group" aria-labelledby={`settings-${provider}-connection`}>
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id={`settings-${provider}-connection`}>Connection</h2>
          {!configured && <p className="settings-group__desc">Connect {info?.label || provider} to use it for chats and background tasks.</p>}
        </div>
      </div>
      <div className="settings-list">
        {details.map(({ label, value }) => (
          <div className="settings-item" key={label}>
            <span className="settings-item__body"><span className="settings-item__title">{label}</span></span>
            <span className="settings-item__value">{value}</span>
          </div>
        ))}
        <div className="settings-item settings-item--block settings-provider-connection">{connection}</div>
      </div>
    </section>
  )

  // Until it is connected, a provider's models and settings cannot be used,
  // so its page is only the way to connect it.
  if (!configured) return <>{connectionSection}{access}</>

  const backgroundSection = (
    <section key="background" className="settings-group" aria-labelledby={`settings-${provider}-background`}>
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id={`settings-${provider}-background`}>Background tasks</h2>
          <p className="settings-group__desc">The model used when background work runs on {info?.label || provider}.</p>
        </div>
      </div>
      <div className="settings-list">
        <BackgroundModel
          provider={provider}
          info={info}
          models={models}
          enabled={enabled}
          model={model}
          effort={effort}
          onModelChange={onModelChange}
          onEffortChange={onEffortChange}
        />
      </div>
    </section>
  )

  const chatModelsSection = (
    <section
      key="chat-models"
      className={`settings-group${chatModelsAttention ? ' settings-setup-target' : ''}`}
      ref={chatModelsRef}
      tabIndex={-1}
      aria-labelledby={`settings-${provider}-chat-models`}
    >
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id={`settings-${provider}-chat-models`}>Chat models</h2>
          <p className="settings-group__desc">Choose which models appear in chat.</p>
        </div>
      </div>
      <div className="settings-list">
        <ChatModelsList provider={provider} backgroundModel={enabled ? model : ''} />
      </div>
      {provider === 'gemini' && (
        <p className="settings-group__foot">
          Paid models need billing. On Prepay, keep a positive balance.{' '}
          <GoogleLink href={AI_STUDIO.billing} className="settings-link gemini-foot-link">Check balance</GoogleLink>
        </p>
      )}
    </section>
  )

  // Moving a focused section in the DOM drops its focus, so the order is the
  // one chosen when the page opened (connectionFirst), never re-decided.
  const orderedSections = connectionFirst
    ? [connectionSection, backgroundSection, chatModelsSection]
    : [backgroundSection, chatModelsSection, connectionSection]

  return (
    <>
      {usage}
      {access}
      {orderedSections}
    </>
  )
}
