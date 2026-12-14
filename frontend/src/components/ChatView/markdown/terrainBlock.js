/* Read an assistant-authored terrain as data, not as executable Page content. */

export function terrainFromToken(token) {
  if (token?.type !== 'code' || token.lang !== 'mobius-terrain'
    || typeof token.text !== 'string' || token.text.length > 512) return null
  let data
  try { data = JSON.parse(token.text) } catch { return null }
  const relief = data?.relief
  return Number.isFinite(relief) && relief >= 0.25 && relief <= 1.25
    ? { relief }
    : null
}
