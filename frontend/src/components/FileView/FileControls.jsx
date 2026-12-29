/* The file view's icon button, and the pill of controls floating over an image or PDF. */
export function IconButton({ icon: Icon, label, ...props }) {
  return (
    <button type="button" className="file-workspace__icon" aria-label={label} title={label} {...props}>
      <Icon width={16} height={16} aria-hidden="true" />
    </button>
  )
}

export function FloatingControls({ idle, label, children }) {
  return (
    <div className="file-controls" role="group" aria-label={label} data-idle={idle || undefined}>
      {children}
    </div>
  )
}
