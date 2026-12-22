import EffortStepper from './EffortStepper.jsx'
import './ModelOption.css'

/**
 * One model in a model picker: the provider logo, the model's name with a
 * line under it, and a round selection mark. The agent list (AgentModelList)
 * and the background-model sheet (ModelSheet) both draw their rows through it,
 * so a model reads the same wherever it is chosen.
 *
 * The logo and the name are two separate buttons when `setup` is passed
 * (`{ label, open }`): the logo opens that provider's setup and never changes
 * the selection, so a disconnected provider stays reachable while its model
 * cannot be picked. Without `setup` the logo is part of the one selection
 * button, so the whole row picks the model.
 *
 * The selected row shows its reasoning-effort stepper underneath when
 * `efforts` lists any (each model has its own scale, see modelEfforts.js);
 * `children` render in the same place, for a surface's own follow-up such as
 * the chat's provider-switch confirmation.
 */
export default function ModelOption({
  Logo,
  label,
  subtitle,
  // The subtitle is a model id rather than words: drawn in the mono face.
  subtitleIsId = false,
  setup = null,
  selected = false,
  disabled = false,
  title,
  onSelect,
  efforts = [],
  effort,
  onEffortChange,
  effortDisabled = false,
  children = null,
}) {
  const icon = <span className="model-option__icon">{Logo && <Logo />}</span>
  return (
    <div>
      <div className={`model-option${selected ? ' model-option--selected' : ''}`}>
        {setup && (
          <button
            type="button"
            className="model-option__icon-button"
            onClick={setup.open}
            aria-label={setup.label}
            title={setup.label}
          >
            {icon}
          </button>
        )}
        <button
          type="button"
          className={`model-option__button${setup ? '' : ' model-option__button--whole'}`}
          onClick={onSelect}
          disabled={disabled}
          aria-pressed={selected}
          title={title}
        >
          {!setup && icon}
          <span className="model-option__main">
            <span className="model-option__title"><span>{label}</span></span>
            {subtitle && (
              <span className={`model-option__sub${subtitleIsId ? ' model-option__sub--id' : ''}`}>{subtitle}</span>
            )}
          </span>
          <span className="model-option__dot" />
        </button>
      </div>
      {selected && efforts.length > 0 && (
        <div className="model-option__effort">
          <EffortStepper
            efforts={efforts}
            value={effort}
            onChange={onEffortChange}
            disabled={effortDisabled}
          />
        </div>
      )}
      {children}
    </div>
  )
}
