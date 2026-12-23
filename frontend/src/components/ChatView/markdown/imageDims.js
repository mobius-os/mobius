/* Intrinsic layout metadata for chat Markdown images. */
function mediaPathname(href) {
  if (!href || typeof href !== 'string') return null
  try {
    return new URL(href, 'https://mobius.local').pathname
  } catch {
    return null
  }
}

export function imageDimensionsForHref(href, mediaDimensions) {
  const pathname = mediaDimensions ? mediaPathname(href) : null
  const value = pathname ? mediaDimensions[pathname] : null
  if (!value || !Number.isInteger(value.width) || !Number.isInteger(value.height)) {
    return null
  }
  const { width, height } = value
  if (width <= 0 || height <= 0) return null
  return { width, height }
}

/**
 * True only when the server looked at this image and recorded it as
 * unreadable (an explicit null). A path missing from the map is unknown, not
 * broken: the map belongs to the saved text, while the displayed text can be
 * newer (live stream, promotion, joined steer replay).
 */
export function imageUnreadableForHref(href, mediaDimensions) {
  const pathname = mediaDimensions ? mediaPathname(href) : null
  return pathname != null && mediaDimensions[pathname] === null
}

/** Geometry is resolved by CSS, never sampled at the last React render. */
export function imageVarsFromDims(width, height) {
  if (!(width > 0) || !(height > 0)) return null
  return { '--md-image-ratio': `${width} / ${height}` }
}
