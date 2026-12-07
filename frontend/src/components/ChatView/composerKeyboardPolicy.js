/**
 * Mobile submit keyboard policy.
 *
 * Sending or queueing a normal message keeps the editor ready for follow-ups.
 * A direct steer carries the same dismiss intent as the fast-forward controls.
 */
export function shouldDismissComposerKeyboardOnSubmit({
  isTouchPrimary = false,
  directSteer = false,
} = {}) {
  return isTouchPrimary && directSteer
}
