// Arrow keys move the choice within a group (wrapping), Home and End jump to
// its ends; only the chosen option is a Tab stop.
export function radioKeys(event, values, index, choose) {
  const last = values.length - 1
  const to = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1, ArrowUp: index - 1, Home: 0, End: last }[event.key]
  if (to === undefined) return
  event.preventDefault()
  const next = to > last ? 0 : to < 0 ? last : to
  choose(values[next])
  event.currentTarget.parentElement?.children[next]?.focus()
}
