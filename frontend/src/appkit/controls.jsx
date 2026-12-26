/* @mobius/ui controls: Button, IconButton. */
import { forwardRef } from 'react'
import { cx } from './internal.js'
import { Spinner } from './feedback.jsx'

/* variant: filled (default, the one main action) | outline | ghost | strong
   (the inverted circle-style main action, e.g. Send or New).
   color: "danger" is a tone (red label and edge), never a red fill.
   size: sm 32 | md 36 (default) | lg 44. A thumb gets 44px either way. */
export const Button = forwardRef(function Button(
  { variant = 'filled', color, size = 'md', block, loading, disabled, icon, iconEnd, type = 'button', className, children, href, ...rest },
  ref,
) {
  const props = {
    ref,
    className: cx('m-btn', className),
    'data-variant': variant === 'filled' ? undefined : variant,
    'data-color': color || undefined,
    'data-size': size === 'md' ? undefined : size,
    'data-block': block ? '' : undefined,
    'data-loading': loading ? '' : undefined,
    'aria-busy': loading || undefined,
    ...rest,
  }
  const content = <>{icon}{children}{iconEnd}{loading ? <Spinner size={16} label="" /> : null}</>
  if (href) {
    // A link has no disabled state of its own: without an address and a click
    // handler it neither opens nor runs anything, and still reads as a link.
    if (disabled || loading) return <a {...props} role="link" aria-disabled="true" onClick={undefined}>{content}</a>
    return <a href={href} {...props}>{content}</a>
  }
  return <button type={type} disabled={disabled || loading} {...props}>{content}</button>
})

/* An icon-only button always carries a name for screen readers. */
export const IconButton = forwardRef(function IconButton({ label, icon, variant = 'ghost', size = 'md', children, ...rest }, ref) {
  return (
    <Button ref={ref} variant={variant} size={size} aria-label={label} title={rest.title ?? label} data-icon-only="" {...rest}>
      {icon || children}
    </Button>
  )
})
