import './ModelHeading.css'

/**
 * The heading over the Brain menu's models: the label and the usage readings.
 * The placeholder shown before ChatSettingsPanel is here renders it too, so
 * both take the same height at every width and text size.
 */
export default function ModelHeading({ loadingProvider = null, children }) {
  return (
    <div className="csp__heading">
      <div className="csp__label">Model</div>
      <div
        className={`csp__usage-key${loadingProvider ? ' csp__usage-key--loading' : ''}`}
        data-provider={loadingProvider || undefined}
        aria-label={children ? 'Brain fill shows provider allowance and context tokens consumed' : undefined}
      >
        {children}
      </div>
    </div>
  )
}
