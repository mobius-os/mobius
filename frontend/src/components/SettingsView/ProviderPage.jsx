/* One AI provider's Settings page: usage, access, background tasks, helpers, chat models, and the connection, each as its own section. */
import { useState } from 'react'
import { Switch } from '@openai/apps-sdk-ui/components/Switch'
import ModelSheet from '../ui/ModelSheet.jsx'
import ChatModelsList from './ChatModelsList.jsx'
import { modelEfforts } from '../ui/modelEfforts.js'
import { AI_STUDIO, GoogleLink } from '../ProviderAuth/GeminiConnection.jsx'
import { backgroundModelEffort } from './useBackgroundAgents.js'

/* One model + effort choice for this provider. `none` is the choice without a
   model: its row title, its line under it and its name in the sheet. */
function ModelChoiceRow({ provider, info, models, use, chosen, model, effort, none, usedFor, onModelChange, onEffortChange }) {
  const [sheetOpen, setSheetOpen] = useState(false)
  const Logo = info?.Logo
  const label = info?.label || provider
  const selectedModel = chosen ? model : ''
  const selectedRow = models.find((m) => m.id === selectedModel)
  const efforts = info?.efforts || []
  const selectedEfforts = modelEfforts(efforts, selectedRow)
  const effortLabel = chosen
    ? (selectedEfforts.find((e) => e.value === effort)?.label || '')
    : ''
  const selectedEffortIndex = Math.max(
    0,
    selectedEfforts.findIndex((candidate) => candidate.value === effort),
  )
  const triggerLabel = chosen
    ? (selectedRow?.label || selectedModel || 'Choose model')
    : none.title
  // This page is one fixed provider, so the sheet lists only its models plus
  // the choice without one. Effort lives in the sheet under the chosen model
  // because each model has its own scale.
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
        className={`settings-item settings-model-row${chosen ? '' : ' settings-model-row--off'}`}
        title={selectedModel || triggerLabel}
        onClick={() => setSheetOpen(true)}
        aria-haspopup="dialog"
        aria-label={`${label} ${use} model: ${triggerLabel}${effortLabel ? `, ${effortLabel} effort` : ''}`}
      >
        <span className="settings-item__body">
          <span className="settings-item__title">{triggerLabel}</span>
          <span className="settings-item__sub">
            {chosen ? (effortLabel ? `${effortLabel} effort` : usedFor) : none.detail}
          </span>
        </span>
        {chosen && effortLabel && (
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
        provider={chosen ? provider : ''}
        model={selectedModel}
        efforts={efforts}
        effort={effort}
        configuredProviders={new Set([provider])}
        onEffortChange={onEffortChange}
        onPick={(pid, id, pickedModel) => {
          onModelChange(id, backgroundModelEffort(efforts, pickedModel, effort))
        }}
        allowNone
        noneLabel={none.option}
        onNone={() => onModelChange('')}
      />
    </>
  )
}

const NO_BACKGROUND = {
  title: 'None', detail: 'Not used for background tasks', option: 'None (disable)',
}

/** The row choosing a provider's background model, or none to leave it out of background work. */
export function BackgroundModel({ enabled, ...row }) {
  return (
    <ModelChoiceRow
      {...row}
      use="background"
      chosen={enabled}
      none={NO_BACKGROUND}
      usedFor="Used for background tasks"
    />
  )
}

function HelpersSection({ provider, info, models, choice, error, onChange }) {
  const label = info?.label || provider
  const titleId = `settings-${provider}-helpers`
  const switchId = `settings-${provider}-helpers-on`
  return (
    <section className="settings-group" aria-labelledby={titleId}>
      <div className="settings-group__head">
        <div className="settings-group__heading">
          <h2 className="settings-group__title" id={titleId}>Helpers</h2>
          <p className="settings-group__desc">Agents can hand part of a task to a helper on {label}.</p>
        </div>
      </div>
      <div className="settings-list">
        <label className="settings-item settings-item--toggle" htmlFor={switchId}>
          <span className="settings-item__body">
            <span className="settings-item__title" id={`${switchId}-title`}>Use for helpers</span>
            <span className="settings-item__sub settings-item__sub--wrap">
              {choice.enabled ? 'Agents may start helpers here' : 'Only when you ask for it by name'}
            </span>
          </span>
          <span className="settings-item__trail">
            <Switch className="settings-switch" id={switchId} aria-labelledby={`${switchId}-title`}
              checked={choice.enabled} onCheckedChange={(enabled) => onChange({ ...choice, enabled })} />
          </span>
        </label>
        <ModelChoiceRow
          provider={provider}
          info={info}
          models={models}
          use="helper"
          chosen={!!choice.model}
          model={choice.model}
          effort={choice.effort}
          none={{
            title: 'Automatic',
            // A chat on another provider has no model to share with this one.
            detail: `The chat's own model, or the default for ${label}`,
            option: 'Automatic',
          }}
          usedFor="Used for helpers"
          onModelChange={(model, effort) => onChange({
            ...choice, model: model || null, effort: model ? effort || null : null,
          })}
          onEffortChange={(effort) => onChange({ ...choice, effort })}
        />
      </div>
      {error && <p className="settings-message settings-message--error" role="alert">{error}</p>}
    </section>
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
 * `helpers` ({ choice, error, onChange }) is this provider's helper choice, or
 * null while the server does not offer one.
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
  helpers = null,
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

  const helpersSection = helpers && (
    <HelpersSection key="helpers" provider={provider} info={info} models={models} {...helpers} />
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
    ? [connectionSection, backgroundSection, helpersSection, chatModelsSection]
    : [backgroundSection, helpersSection, chatModelsSection, connectionSection]

  return (
    <>
      {usage}
      {access}
      {orderedSections}
    </>
  )
}
