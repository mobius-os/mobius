// The one line a queued message shows while closed: its first line with text.
// The row cuts it to its own width; `multiline` says more follows below it.
export function queuedPreview(text) {
  const [firstLine = '', ...rest] = text.trim().split('\n')
  const multiline = rest.length > 0
  return { preview: firstLine + (multiline ? ' …' : ''), multiline }
}

// Names a message's attached files: the first name, plus how many more. A
// message that is only a picture has no text at all, so this is its whole row;
// beside text the tray shows only the count and keeps this as its label.
export function queuedFilesLabel(attachments) {
  const names = (attachments || []).map(file => file?.name).filter(Boolean)
  if (names.length === 0) return ''
  return names.length === 1 ? names[0] : `${names[0]} +${names.length - 1} more`
}
