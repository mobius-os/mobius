import './Button.css'

/**
 * Button — the shell's one text button (see Button.css for the look).
 *
 * - `variant`: "filled" (default, the one main action), "outline" or "ghost".
 * - `color="danger"`: a destructive action, a red label and edge on any type.
 * - `size`: "sm" (row action), "md" (default, card or dialog answer) or "lg"
 *   (a form's call to action).
 * - `block`: fill the row.
 * - `href`: render a link that looks like the button.
 * - `as="span"`: only the look, for the call to action drawn inside a row
 *   that is itself the button (Settings' "Connect"), where a nested button
 *   would be invalid.
 * - `className`: the caller's own placement (width, margin, grid slot).
 * Everything else (ref, onClick, disabled, aria-*) goes to the element.
 */
export default function Button({ variant = 'filled', color, size = 'md', block, className, href, type, as, ...rest }) {
  const shared = {
    className: buttonClassName(className),
    'data-variant': variant,
    'data-color': color || undefined,
    'data-size': size,
    'data-block': block ? '' : undefined,
  }
  if (as === 'span') return <span {...shared} {...rest} />
  if (href != null) return <a href={href} {...shared} {...rest} />
  return <button type={type || 'button'} {...shared} {...rest} />
}

export function buttonClassName(className) {
  return className ? `m-btn ${className}` : 'm-btn'
}
