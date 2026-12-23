// "Let the agent change Möbius itself": the words of its Settings row and of
// the confirmation that turning it on asks for (backend platform_edit_mode).

export const EDIT_MODE_TITLE = 'Let the agent change Möbius itself'

// What turning it on allows, in plain words. Turning it off needs no
// confirmation: it only makes the agent ask first.
export const EDIT_MODE_CONFIRM = Object.freeze({
  title: `${EDIT_MODE_TITLE}?`,
  points: Object.freeze([
    'The agent may edit Möbius’s own code: the chat screen, the server, and the instructions and skills Möbius ships with.',
    'Some changes apply at once, others after a restart.',
    'A mistake can break parts of Möbius. You can always go back in Updates › Version › View changes.',
    'Your apps, files and settings don’t depend on this switch.',
  ]),
  confirmLabel: 'Turn on',
})

/** The row's one-line state. */
export function editModeLine(allowed, { loadError = false } = {}) {
  if (allowed === true) return 'On. The agent may change Möbius’s own code. Changes show in Updates › Version.'
  if (allowed === false) return 'Off. The agent asks you first when a task needs it.'
  return loadError ? 'Unavailable' : 'Checking…'
}

/**
 * Turn the switch on or off. Turning on saves only once the owner confirms
 * (`confirm()` resolves true); turning off saves at once. Resolves to what
 * `save` returned, or null when the owner cancelled.
 */
export async function chooseEditMode(next, { confirm, save }) {
  if (next && !(await confirm())) return null
  return save(next)
}
