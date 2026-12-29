/* Keep a press or drag from selecting text on the page.

   `user-select` on the body is inherited, so setting it restyles every element
   of every open chat, once on press and once on release: with a long chat open
   that alone delayed each tap on a drawer row. Refusing the selection as it
   starts costs nothing. iOS does not report a long press's selection that way,
   so only there the style stays. */
const styleOnly = () => globalThis.CSS?.supports?.('-webkit-touch-callout', 'none') === true
// Two fingers can hold two rows: the first lock saves the style, the last one
// puts it back.
let styleLocks = 0
let styleBefore = null

/** Start refusing new text selections; returns the function that stops. */
export function lockTextSelection() {
  if (styleOnly()) {
    const { style } = document.body
    if (styleLocks++ === 0) {
      styleBefore = { userSelect: style.userSelect, webkitUserSelect: style.webkitUserSelect }
      Object.assign(style, { userSelect: 'none', webkitUserSelect: 'none' })
    }
    return () => { if (--styleLocks === 0) Object.assign(style, styleBefore) }
  }
  // Its own listener, so overlapping locks each end only themselves.
  const refuse = event => event.preventDefault()
  document.addEventListener('selectstart', refuse, { capture: true })
  return () => document.removeEventListener('selectstart', refuse, { capture: true })
}
