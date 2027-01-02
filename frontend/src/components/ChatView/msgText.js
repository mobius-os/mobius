/** One line a guest's own agent shows everyone while it works. */
export function isGuestAgentNote(message) {
  return message?.kind === 'guest_agent_note'
}

/** What a shared chat's guest and their own agent say to each other in it: what
 * they asked (`guest_ask`) and what it wrote (`guest_agent`, and its notes).
 * None of it is said to this chat's agent. */
export function isGuestSideMessage(message) {
  return message?.kind === 'guest_ask' || message?.kind === 'guest_agent' || isGuestAgentNote(message)
}

/** A user-slot row's words as the screen shows them. Only a person's message
 * to this chat's agent carries hidden augmentation: in what a guest and their
 * own agent say, text that looks like it is shown, so nobody is told less than
 * the chat's agent is. */
export function shownUserText(message, text = message.content) {
  return isGuestSideMessage(message) ? (text || '') : stripAugmentation(text || '')
}

export function stripAugmentation(text) {
  let cleaned = text.replace(/\s*<agent_experience>[\s\S]*?<\/agent_experience>\s*/g, '\n\n')
  // An embedded app (window.mobius.chat getContext) appends a compact
  // <app_state> block to the SENT message so the agent has live app context.
  // It's machinery, not the user's words — hide it from the displayed
  // transcript exactly like <agent_experience>. The persisted content keeps it
  // for the model; only the on-screen render is cleaned.
  cleaned = cleaned.replace(/\s*<app_state>[\s\S]*?<\/app_state>\s*/g, '\n\n')
  // Preserve a paragraph boundary when removing the hidden attachment manifest.
  // Multiple queued messages are joined with a single newline before steering;
  // if an image-bearing message contributes a trailing "Files in this session"
  // block, deleting the block AND all surrounding whitespace glues the next
  // queued message directly onto the previous one. Replace only the manifest
  // and its surrounding whitespace, not blank lines within the user's text.
  cleaned = cleaned.replace(/(?:\s*\[Files in this session:\n[\s\S]*?\]\s*)+/g, '\n')
  return cleaned.trim()
}
