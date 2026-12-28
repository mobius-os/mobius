import { keepTypingFocus, releaseHiddenTypingFocus } from '../../lib/softKeyboard.js'

/**
 * Keep a touch on a composer-adjacent action from closing an open keyboard and
 * moving the target before activation, and from reopening one the owner put
 * away. Mouse and keyboard activation retain the button's native click path.
 * Only controls that can move before Safari's delayed click opt into immediate
 * touchend activation.
 */
export function composerAdjacentActionProps(
  activate,
  { activateOnTouchEnd = false } = {},
) {
  const props = {
    onPointerDown(event) {
      keepTypingFocus(event)
    },
    onClick() {
      activate()
    },
  }
  if (activateOnTouchEnd) {
    props.onTouchEnd = event => {
      event.preventDefault()
      releaseHiddenTypingFocus()
      activate()
    }
  }
  return props
}
