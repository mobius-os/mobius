/* @mobius/ui feedback: Spinner. */
import { cx } from './internal.js'

export function Spinner({ size = 20, label = 'Loading', className }) {
  return (
    <span className={cx('m-spinner', className)} style={{ '--m-spinner': `${size}px` }}
      role={label ? 'status' : undefined} aria-label={label || undefined} aria-hidden={label ? undefined : 'true'} />
  )
}
