/* A `mobius-widget` fence in an assistant reply names a saved home-screen
   widget: {"id": "minesweeper"}. The block draws the saved spec live (see
   lib/widgets/previewFrame.js); it carries no spec itself, so an old reply
   always shows the widget as it is saved now. A fence that fails this check
   stays an ordinary code block. */

const WIDGET_ID = /^[a-z][a-z0-9-]{0,47}$/
const MAX_JSON = 1024

export function widgetBlockFromToken(token) {
  if (token?.type !== 'code' || token.lang !== 'mobius-widget'
    || typeof token.text !== 'string' || token.text.length > MAX_JSON) return null
  let value
  try { value = JSON.parse(token.text) } catch { return null }
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  return typeof value.id === 'string' && WIDGET_ID.test(value.id) ? { id: value.id } : null
}
